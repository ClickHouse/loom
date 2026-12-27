/**
 * Users › Operator access › Owner address: the email the org's owner claim was made for,
 * which org.create named or a self-service sign-up verified. After that only the org's own
 * admins change it, each on their own sign-in: org.owner.set refuses a token of another org
 * and a platform admin's token of this one, which other pages count as an org admin's, so
 * the panel shows such a token the address without the change.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { WhoAmI } from "../../api";
import { getOrgOwner, setOrgOwner } from "../../api/orgOwner";
import { ApiError } from "../../lib/errors";
import { useAbortableEffect } from "../../lib/hooks";
import { toast, toastError } from "../../components/Toast";
import { TableSkeleton } from "../../components/Skeleton";
import { ListState } from "../../components/ui/ListState";
import { Panel, SectionHeading } from "../../components/ui";

/** A Postgres deployment with no router keeps no org directory, so no owner address: only a
 *  configuration change ends it. */
function noDirectory(e: unknown): boolean {
  return e instanceof ApiError && e.code === "ORG_REGISTRY_UNAVAILABLE";
}

/** Whether org.owner.set can take the token: one minted with org_admin itself
 *  (`authz.holds_org_admin`), never a scoped or delegated one. */
function changesOwner(whoami: WhoAmI | null): boolean {
  if (!whoami?.authenticated || whoami.delegated || whoami.ns_roles) return false;
  return (whoami.roles ?? []).some((r) => r.toLowerCase() === "org_admin");
}

export function OwnerAddress({ org, whoami }: { org: string; whoami: WhoAmI | null }) {
  const [owner, setOwner] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      getOrgOwner(org, signal)
        .then((o) => live() && setOwner(o.owner_email))
        .catch((e) => live() && setError(e));
    },
    [org, reads],
  );

  const save = async () => {
    setBusy(true);
    try {
      const saved = await setOrgOwner(org, draft.trim());
      setOwner(saved.owner_email);
      setDraft("");
      toast(
        saved.changed
          ? `The owner address of ${org} is now ${saved.owner_email}`
          : `${saved.owner_email} already was the owner address of ${org}`,
        "ok",
      );
    } catch (e) {
      toastError("Saving the owner address failed", e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Panel>
      <SectionHeading
        label="Owner address"
        level={2}
        caption="The email the org's owner claim was made for. Only the org's admins change it."
      />
      {noDirectory(error) ? (
        <p className="mt-3 text-sm text-text-muted">
          This deployment keeps no org directory, so no owner address: under the Postgres storage authority a router
          keeps it.
        </p>
      ) : (
        <>
          {!!error && (
            <ListState kind="error" things="the owner address" error={error} onRetry={() => setReads((n) => n + 1)} />
          )}
          {!error && owner === null && <TableSkeleton label="Loading the owner address" rows={1} />}
          {!error && owner !== null && (
            <p className="mt-3 text-sm">
              {owner ? <span className="font-mono">{owner}</span> : `${org} has no owner address.`}
            </p>
          )}
          {changesOwner(whoami) ? (
            <div className="mt-3 flex flex-wrap items-end gap-3">
              <TextField
                id="owner-address"
                label="New owner address"
                type="email"
                value={draft}
                onChange={setDraft}
                maxLength={320}
              />
              <Button
                type="primary"
                htmlType="button"
                disabled={busy || draft.trim() === ""}
                onClick={() => void save()}
              >
                Save address
              </Button>
            </div>
          ) : (
            <p className="mt-3 text-sm text-text-muted">
              Only an org admin of {org} changes it, signed in on their own token: a platform admin's token cannot.
            </p>
          )}
        </>
      )}
    </Panel>
  );
}
