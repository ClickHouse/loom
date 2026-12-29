import { lazy, Suspense, useId, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  clearExtractionPolicy,
  getExtractionPolicy,
  getOrgModelCalls,
  getOrgPublicGrants,
  setExtractionPolicy,
  setOrgModelCalls,
  setOrgPublicGrants,
  type ExtractionPolicy,
  type OrgModelCalls,
  type OrgPublicGrants,
  type PolicyScope,
} from "../../api/guardrails";
import {
  PUBLIC_COUNTS_UNREAD,
  PUBLIC_NONE_HELD,
  PUBLIC_SWITCH_LABEL,
  PUBLIC_SWITCH_ON_REASON,
  PUBLIC_SWITCH_REMOVALS,
  publicHeldWords,
} from "../../lib/publicGrantWords";
import { orgWideAdmin } from "../../lib/publicGrantGate";
import { useIdentity, useStore } from "../../lib/state";
import { hasPlatformAdminClaim } from "../../lib/role";
import { useAbortableEffect } from "../../lib/hooks";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { ListState } from "../../components/ui/ListState";
import { Alert, ListTime, LoadingSkeleton, Panel, SectionHeading } from "../../components/ui";
import { SkeletonText } from "../../components/Skeleton";

// Loaded when its panel is opened: the page's own chunk carries no part of it.
const OutboundScreenTermsList = lazy(() =>
  import("./OutboundScreenTerms").then((m) => ({ default: m.OutboundScreenTermsList })),
);

// The server's cap on one scope's rules (server/memory/domain/extraction_policy.py).
const MAX_RULES_CHARS = 4096;
// The server's cap on a switch's reason (server/identity/api/models_model_calls.py,
// models_public_grants.py).
const MAX_REASON_CHARS = 500;

/**
 * The org admin's guardrails: the rules every extraction follows (the org's, and what this
 * namespace adds), the switch that stops every model call for the org's content, the switch
 * that lets the org's grants to `public` serve, and the terms the outbound screen keeps out of
 * answers for a wider audience.
 * Their ops are ORG_ADMIN, so the page shows these panels to an org admin claim only. The
 * namespace's rules need a picked namespace; the org's panels do not.
 */
export function OrgGuardrails() {
  const identity = useIdentity();
  // Each panel is keyed by the scope it reads: a switch mounts a new one, so nothing a panel
  // holds (a draft, a busy save, a late answer) reaches another scope.
  return (
    <div className="mt-8 space-y-6">
      <ModelCallsPanel key={`calls/${identity.org}`} />
      <PublicGrantsPanel key={`public/${identity.org}`} />
      <ExtractionRules key={`org/${identity.org}`} scope="org" />
      {identity.namespace && <ExtractionRules key={`ns/${identity.org}/${identity.namespace}`} scope="namespace" />}
      <OutboundScreenTerms key={`screen/${identity.org}`} />
    </div>
  );
}

function ExtractionRules({ scope }: { scope: PolicyScope }) {
  const identity = useIdentity();
  const [policy, setPolicy] = useState<ExtractionPolicy | null>(null);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);
  const where = scope === "org" ? identity.org : identity.namespace;

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      getExtractionPolicy(identity, scope, { signal })
        .then((p) => {
          if (!live()) return;
          setPolicy(p);
          setDraft(p.policy);
        })
        .catch((e) => live() && setError(e));
    },
    [reload],
  );

  const save = async (clear: boolean) => {
    setBusy(true);
    try {
      const p = clear
        ? await clearExtractionPolicy(identity, scope)
        : await setExtractionPolicy(identity, scope, draft.trim());
      setPolicy(p);
      setDraft(p.policy);
      // Name the panel's scope: a save can answer after a switch.
      toast(`Rules ${clear ? "removed" : "saved"} for ${where}`, "ok");
    } catch (e) {
      toastError("Save failed", e);
    } finally {
      setBusy(false);
    }
  };

  const title = scope === "org" ? "Extraction rules for the org" : `Extraction rules added for ${identity.namespace}`;
  const fieldId = `extraction-rules-${scope}`;
  const changed = policy !== null && draft.trim() !== policy.policy;
  return (
    <Panel>
      <SectionHeading
        label={title}
        level={2}
        caption={
          scope === "org"
            ? "What extraction never stores, in plain language. Every namespace follows them."
            : "Followed after the org's rules, in this namespace only."
        }
      />
      {!!error && (
        <ListState kind="error" things="extraction rules" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && policy === null && (
        <LoadingSkeleton label="Loading extraction rules">
          <SkeletonText lines={2} />
        </LoadingSkeleton>
      )}
      {policy && (
        <div className="mt-3 space-y-3">
          <TextAreaField
            id={fieldId}
            label={scope === "org" ? "Rules for the org" : `Rules for ${identity.namespace}`}
            value={draft}
            onChange={setDraft}
            rows={4}
            maxLength={MAX_RULES_CHARS}
            placeholder="Never store credentials, payment card data or health data."
          />
          {policy.updated_by && (
            <p className="text-xs text-text-muted">
              Set by {policy.updated_by} {policy.updated_at && <ListTime time={policy.updated_at} quiet />}
            </p>
          )}
          <div className="flex justify-end gap-2">
            {policy.policy && (
              <Button
                type="secondary"
                htmlType="button"
                disabled={busy}
                onClick={async () => {
                  const ok = await confirmAction({
                    title: `Remove the extraction rules for ${where}?`,
                    confirmLabel: "Remove",
                    danger: true,
                  });
                  if (ok) {
                    void save(true);
                  }
                }}
              >
                Remove
              </Button>
            )}
            <Button
              type="primary"
              htmlType="button"
              disabled={busy || !changed || draft.trim() === ""}
              onClick={() => void save(false)}
            >
              Save rules
            </Button>
          </div>
        </div>
      )}
    </Panel>
  );
}

function ModelCallsPanel() {
  const identity = useIdentity();
  const platformAdmin = useStore((s) => hasPlatformAdminClaim(s.whoami));
  const [state, setState] = useState<OrgModelCalls | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      getOrgModelCalls(identity.org, { signal })
        .then((calls) => live() && setState(calls))
        .catch((e) => live() && setError(e));
    },
    [reload],
  );

  const flip = async (enabled: boolean) => {
    if (
      !enabled &&
      !(await confirmAction({
        title: `Stop every model call for ${identity.org}?`,
        message:
          "Until calls are switched back on, search and every write that embeds are refused, and no extraction or answer runs for the org's content. Reads by key and deletes still answer.",
        confirmLabel: "Switch off",
        danger: true,
      }))
    )
      return;
    setBusy(true);
    try {
      setState(await setOrgModelCalls(identity.org, enabled, reason.trim()));
      setReason("");
      toast(`Model calls ${enabled ? "on" : "off"} for ${identity.org}`, "ok");
    } catch (e) {
      toastError("Change failed", e);
    } finally {
      setBusy(false);
    }
  };

  // Under a platform admin's lock the org's admins may still switch calls off, never on;
  // a platform admin may.
  const lockedOff = !!state?.locked && !state.enabled && !platformAdmin;
  return (
    <Panel>
      <SectionHeading
        label="Model calls"
        level={2}
        caption={`Whether Loom may send ${identity.org}'s content to a model at all.`}
      />
      {!!error && (
        <ListState kind="error" things="the model call setting" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && state === null && (
        <LoadingSkeleton label="Loading the model call setting">
          <SkeletonText lines={2} />
        </LoadingSkeleton>
      )}
      {state && (
        <div className="mt-3 space-y-3">
          {!lockedOff && (
            <TextField
              id="model-calls-reason"
              label="Reason (sent with the switch)"
              value={reason}
              onChange={setReason}
              maxLength={MAX_REASON_CHARS}
            />
          )}
          <div className="flex flex-wrap items-center gap-3">
            <Switch
              label="Model calls"
              checked={state.enabled}
              disabled={busy || lockedOff}
              onCheckedChange={(v) => void flip(v === true)}
            />
            <Badge text={state.enabled ? "On" : "Off"} state={state.enabled ? "success" : "danger"} size="sm" />
            {state.locked && <Badge text={`Locked by ${state.locked_by}`} state="warning" size="sm" />}
          </div>
          {lockedOff && (
            <Alert
              state="warning"
              text="A platform admin locked model calls off for this org; only they can switch them on."
            />
          )}
          {state.updated_by && (
            <p className="text-xs text-text-muted">
              Last changed by {state.updated_by} {state.updated_at && <ListTime time={state.updated_at} quiet />}
              {state.reason && <>: {state.reason}</>}
            </p>
          )}
        </div>
      )}
    </Panel>
  );
}

/** The org's switch for its grants to `public`, off by default. Turning it on confirms that what
 *  those grants name can be read by anyone a reply goes to; turning it off that they stop
 *  serving. Both say how many collections and repositories hold one, and that labels resting on
 *  what the public reads may apply again. Either way the grants stay stored. */
function PublicGrantsPanel() {
  const identity = useIdentity();
  // Turning the switch on takes the org-wide view (`authz.org_wide_admin`): an org admin on
  // a scoped or delegated token turns it off only.
  const mayTurnOn = useStore((s) => orgWideAdmin(s.whoami));
  const [state, setState] = useState<OrgPublicGrants | null>(null);
  const [reason, setReason] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState(false);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      getOrgPublicGrants(identity.org, { signal })
        .then((s) => live() && setState(s))
        .catch((e) => live() && setError(e));
    },
    [reload],
  );

  // The counts in words: null when either could not be read, and no count clause when none holds one.
  const held = state && publicHeldWords(state.collections, state.repositories);
  const noneHeld = state?.collections === 0 && state.repositories === 0;
  const counted = held && !noneHeld ? held : null;

  const flip = async (enabled: boolean) => {
    const ok = await confirmAction(
      enabled
        ? {
            title: `Turn public grants on for ${identity.org}?`,
            message: `Collections and repositories granted readable outside the org can then be read by anyone a reply goes to, people outside the org included.${counted ? ` ${counted} hold such a grant now.` : ""} ${PUBLIC_SWITCH_REMOVALS}`,
            confirmLabel: "Turn on",
            danger: true,
          }
        : {
            title: `Turn public grants off for ${identity.org}?`,
            message: `Grants readable outside the org stop serving.${counted ? ` ${counted} hold such a grant now.` : ""} The grants stay, and serve again when public grants are turned back on. ${PUBLIC_SWITCH_REMOVALS}`,
            confirmLabel: "Turn off",
            danger: true,
          },
    );
    if (!ok) return;
    setBusy(true);
    try {
      setState(await setOrgPublicGrants(identity.org, enabled, reason.trim()));
      setReason("");
      toast(`Public grants ${enabled ? "on" : "off"} for ${identity.org}`, "ok");
    } catch (e) {
      toastError("Change failed", e);
    } finally {
      setBusy(false);
    }
  };

  const offOnly = !!state && !state.enabled && !mayTurnOn;
  return (
    <Panel>
      <SectionHeading
        label={PUBLIC_SWITCH_LABEL}
        level={2}
        caption={`Whether grants readable outside the org serve in ${identity.org}, and whether new ones can be made. Off by default.`}
      />
      {!!error && (
        <ListState
          kind="error"
          things="the public grant setting"
          error={error}
          onRetry={() => setReload((n) => n + 1)}
        />
      )}
      {!error && state === null && (
        <LoadingSkeleton label="Loading the public grant setting">
          <SkeletonText lines={2} />
        </LoadingSkeleton>
      )}
      {state && (
        <div className="mt-3 space-y-3">
          {!offOnly && (
            <TextField
              id="public-grants-reason"
              label="Reason (sent with the public grants switch)"
              value={reason}
              onChange={setReason}
              maxLength={MAX_REASON_CHARS}
            />
          )}
          <div className="flex flex-wrap items-center gap-3">
            <Switch
              label={PUBLIC_SWITCH_LABEL}
              checked={state.enabled}
              disabled={busy || offOnly}
              onCheckedChange={(v) => void flip(v === true)}
            />
            <Badge text={state.enabled ? "On" : "Off"} state={state.enabled ? "warning" : "neutral"} size="sm" />
          </div>
          {offOnly && <p className="text-xs text-text-muted">{PUBLIC_SWITCH_ON_REASON}</p>}
          <p className="text-xs text-text-muted">
            {held === null
              ? PUBLIC_COUNTS_UNREAD
              : noneHeld
                ? PUBLIC_NONE_HELD
                : `${held} hold a public grant${state.enabled ? "." : ", which serves nothing while this is off."}`}
          </p>
          {state.updated_by && (
            <p className="text-xs text-text-muted">
              Last changed by {state.updated_by} {state.updated_at && <ListTime time={state.updated_at} quiet />}
              {state.reason && <>: {state.reason}</>}
            </p>
          )}
        </div>
      )}
    </Panel>
  );
}

function OutboundScreenTerms() {
  const [open, setOpen] = useState(false);
  const [opened, setOpened] = useState(false);
  const region = useId();
  return (
    <Panel>
      <SectionHeading
        label="Outbound screen terms"
        level={2}
        caption="Before an assistant answer reaches more people than the one who asked, the screen redacts these terms and the details below, or withholds the answer. An operator of this deployment turns the screen on."
      />
      <Button
        type="empty"
        htmlType="button"
        className="mt-2"
        iconLeft={open ? "chevron-down" : "chevron-right"}
        aria-expanded={open}
        aria-controls={region}
        onClick={() => {
          setOpen((v) => !v);
          setOpened(true);
        }}
      >
        {open ? "Hide the terms" : "Show the terms"}
      </Button>
      <div id={region} hidden={!open}>
        {opened && (
          <Suspense
            fallback={
              <LoadingSkeleton label="Loading outbound screen terms">
                <SkeletonText lines={3} />
              </LoadingSkeleton>
            }
          >
            <OutboundScreenTermsList />
          </Suspense>
        )}
      </div>
    </Panel>
  );
}
