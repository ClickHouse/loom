/**
 * Users › Operator access: the org's live platform grants. Each lets one operator of the
 * deployment, spelled `platform:<subject>`, read or write one namespace of the org until it
 * ends, at most 30 days after it is given, and each namespace it admits writes an audit row.
 * org.platform_grants lists them, and grants.create gives one, only on an org admin's own
 * token of the org (`holdsOrgAdmin`), so the list and the form show for that token alone.
 * With sign-in off the list reads and a grant is refused, so the list shows without the
 * form.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { WhoAmI } from "../../api";
import { createGrant, revokeGrant } from "../../api/grants";
import {
  listPlatformGrants,
  PLATFORM_GRANT_DAYS,
  PLATFORM_GRANT_ROLES,
  PLATFORM_PREFIX,
  platformGrantExpiry,
  type PlatformGrantRole,
  type PlatformGrants,
} from "../../api/platformGrants";
import { useAbortableEffect } from "../../lib/hooks";
import { holdsOrgAdmin } from "../../lib/namespaceUpdate";
import { oneOf } from "../../lib/oneOf";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { TableSkeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { ListTime } from "../../components/ui/ListTime";
import { Panel, SectionHeading } from "../../components/ui";

// The server's cap on a grant's reason (server/identity/api/models_grants.py).
const MAX_REASON_CHARS = 500;
const DAY_CHOICES = [1, 7, 14, PLATFORM_GRANT_DAYS].map(String);
const ROLE_LABELS: Record<PlatformGrantRole, string> = {
  viewer: "Viewer (reads)",
  writer: "Writer (reads and writes)",
};

export function OperatorAccess({ org, whoami }: { org: string; whoami: WhoAmI | null }) {
  const [grants, setGrants] = useState<PlatformGrants | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const own = holdsOrgAdmin(whoami, org);
  const lists = own || whoami?.authenticated === false;
  useAbortableEffect(
    (signal, live) => {
      if (!lists) return;
      setError(null);
      listPlatformGrants(org, { signal })
        .then((g) => live() && setGrants(g))
        .catch((e) => live() && setError(e));
    },
    [org, reads, lists],
  );
  const reload = () => setReads((n) => n + 1);

  const end = async (namespace: string, subject: string) => {
    const ok = await confirmAction({
      title: `End ${subject}'s access to ${namespace}?`,
      message: "The operator's next request to the namespace is refused.",
      confirmLabel: "End access",
      danger: true,
    });
    if (!ok) return;
    try {
      await revokeGrant({ org, namespace }, subject);
      toast(`${subject} no longer reaches ${namespace}`, "ok");
      reload();
    } catch (e) {
      toastError("Ending the access failed", e);
    }
  };

  return (
    <div className="space-y-6">
      <p className="m-0 max-w-[72ch] text-sm text-text-muted">
        An operator of this Loom deployment reads or writes a namespace of {org} only through a grant given here, for at
        most {PLATFORM_GRANT_DAYS} days. Every namespace a grant lets the operator into is written to the audit log as a
        platform access.
      </p>
      {own ? (
        <GrantForm org={org} onGranted={reload} />
      ) : (
        <p className="m-0 text-sm text-text-muted">
          Only an org admin of {org}, signed in on their own token, gives an operator access.
        </p>
      )}
      <Panel>
        <SectionHeading label="Live grants" level={2} caption="Soonest to end first." />
        {lists ? (
          <>
            {!!error && <ListState kind="error" things="the operator grants" error={error} onRetry={reload} />}
            {!error && grants === null && <TableSkeleton label="Loading the operator grants" rows={2} />}
            {!error && grants?.grants.length === 0 && (
              <p className="mt-3 text-sm text-text-muted">No operator reaches a namespace of {org}.</p>
            )}
            {!error && grants && grants.grants.length > 0 && (
              <ul className="mt-3 divide-y divide-border-default">
                {grants.grants.map((g) => (
                  <li
                    key={`${g.namespace}/${g.subject}`}
                    className="flex flex-wrap items-start justify-between gap-3 py-3"
                  >
                    <div className="min-w-0 space-y-1 text-sm">
                      <p className="m-0">
                        <span className="font-mono">{g.subject}</span> · {g.role} on{" "}
                        <span className="font-mono">{g.namespace}</span>
                      </p>
                      <p className="m-0 text-text-muted">
                        Ends {g.expires_at ? <ListTime time={g.expires_at} quiet /> : "never"} · given by {g.granted_by}{" "}
                        <ListTime time={g.granted_at} quiet />
                      </p>
                      {g.reason && <p className="m-0 text-text-muted">{g.reason}</p>}
                    </div>
                    <Button type="secondary" htmlType="button" onClick={() => void end(g.namespace, g.subject)}>
                      End access
                    </Button>
                  </li>
                ))}
              </ul>
            )}
            {grants?.truncated && (
              <p className="mt-3 text-xs text-text-muted">The first {grants.grants.length} are listed.</p>
            )}
          </>
        ) : (
          <p className="mt-3 text-sm text-text-muted">
            Only an org admin of {org}, signed in on their own token, lists them.
          </p>
        )}
      </Panel>
    </div>
  );
}

function GrantForm({ org, onGranted }: { org: string; onGranted: () => void }) {
  const [namespace, setNamespace] = useState("");
  const [operator, setOperator] = useState("");
  const [role, setRole] = useState<PlatformGrantRole>("viewer");
  const [days, setDays] = useState("7");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  // The operator's subject without the prefix, which the form adds.
  const subject = operator.trim().replace(/^platform:/i, "");
  const ready = namespace.trim() !== "" && subject !== "" && reason.trim() !== "";

  const grant = async () => {
    setBusy(true);
    const expiresAt = platformGrantExpiry(Number(days));
    try {
      await createGrant({ org, namespace: namespace.trim() }, `${PLATFORM_PREFIX}${subject}`, role, {
        expiresAt,
        reason: reason.trim(),
      });
      toast(`${PLATFORM_PREFIX}${subject} reaches ${namespace.trim()} for ${days} days`, "ok");
      setOperator("");
      setReason("");
      onGranted();
    } catch (e) {
      toastError("Giving the access failed", e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Panel>
      <SectionHeading
        label="Give an operator access"
        level={2}
        caption="To a namespace that is neither restricted nor a collection."
      />
      <div className="mt-3 grid gap-3 sm:grid-cols-2">
        <TextField id="operator-namespace" label="Namespace" value={namespace} onChange={setNamespace} />
        <TextField id="operator-subject" label="Operator" value={operator} onChange={setOperator} />
        <Select
          label="Role"
          value={role}
          onSelect={(value) => {
            const v = oneOf(PLATFORM_GRANT_ROLES, value);
            if (v !== null) setRole(v);
          }}
        >
          {PLATFORM_GRANT_ROLES.map((r) => (
            <Select.Item key={r} value={r}>
              {ROLE_LABELS[r]}
            </Select.Item>
          ))}
        </Select>
        <Select label="Ends after" value={days} onSelect={setDays}>
          {DAY_CHOICES.map((d) => (
            <Select.Item key={d} value={d}>
              {d === "1" ? "1 day" : `${d} days`}
            </Select.Item>
          ))}
        </Select>
      </div>
      <div className="mt-3">
        <TextField
          id="operator-reason"
          label="Reason (required)"
          value={reason}
          onChange={setReason}
          maxLength={MAX_REASON_CHARS}
        />
      </div>
      <div className="mt-3 flex justify-end">
        <Button type="primary" htmlType="button" disabled={busy || !ready} onClick={() => void grant()}>
          Give access
        </Button>
      </div>
    </Panel>
  );
}
