import { useRef, useState, type ReactNode } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { Table } from "@clickhouse/click-ui/Table";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  createOrg,
  deleteOrg,
  getOrg,
  listOrgs,
  orgNameRefusal,
  updateOrg,
  withoutClaim,
  type Org,
  type OrgChange,
  type OrgClaimed,
  type OrgFilters,
  type OrgPage,
  type OrgOrigin,
  type OrgState,
} from "../../api/orgs";
import { useStore } from "../../lib/state";
import { canAdministerOrgs } from "../../lib/role";
import { useAbortableEffect, useVisiblePoll } from "../../lib/hooks";
import { humanizeError } from "../../lib/errorWords";
import { ApiError } from "../../lib/errors";
import { listTimeTitle } from "../../lib/format";
import { CopyButton } from "../../components/CopyButton";
import { EmptyState } from "../../components/EmptyState";
import { ListState } from "../../components/ui/ListState";
import { ListToolbar } from "../../components/ui/ListToolbar";
import { ListTime } from "../../components/ui/ListTime";
import { RowMenu, type RowMenuItem } from "../../components/ui/RowMenu";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { fieldError } from "../../components/ui/fieldError";
import { TableSkeleton } from "../../components/Skeleton";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError, toastErrorLine } from "../../components/Toast";
import { Alert, PageHeader } from "../../components/ui";
import { PageContainer } from "../../layout/PageContainer";

const STATE_BADGE: Record<string, BadgeState> = {
  active: "success",
  suspended: "warning",
  deleting: "danger",
  deleted: "neutral",
};
const STATES: Record<OrgState, string> = {
  active: "Active",
  suspended: "Suspended",
  deleting: "Deleting",
  deleted: "Deleted",
};
const ORIGINS: Record<OrgOrigin, string> = {
  admin: "Platform admin",
  self_service: "Sign-up",
  backfill: "Backfill",
  config: "Configuration",
};
const ALL = "all";
// How often an org this page deleted is read again until its rows are erased.
const POLL_MS = 15_000;

/** A row changed since it was read: org.update answers 409 PRECONDITION_FAILED for a stale
 *  version. Its other reasons (a state a later build wrote, the org's cell) say more in the
 *  server's words. */
function staleVersion(e: unknown): boolean {
  return e instanceof ApiError && e.code === "PRECONDITION_FAILED" && (e.detail.reason ?? "version") === "version";
}

function claimWords(o: Org): ReactNode {
  if (o.owner_claim_expires_at) {
    return (
      <>
        Open until <ListTime time={o.owner_claim_expires_at} quiet />
      </>
    );
  }
  if (o.claimed_at) {
    return (
      <>
        Claimed <ListTime time={o.claimed_at} quiet />
      </>
    );
  }
  return o.owner_claim_version > 0 ? "Expired unclaimed" : "None issued";
}

/**
 * A platform admin's org directory: every org of the deployment, with a router or without
 * one. An org is created here; renamed, suspended, reactivated or given a new owner claim at
 * its row's version; and deleted once suspended. The org ops need auth on, so the page and
 * its entry are a platform admin's on such a server alone.
 */
export function Orgs() {
  const whoami = useStore((s) => s.whoami);
  const allowed = canAdministerOrgs(whoami);
  const [state, setState] = useState<OrgState | "">("");
  const [origin, setOrigin] = useState<OrgOrigin | "">("");
  // The orgs read and the cursor of the page after them.
  const [list, setList] = useState<OrgPage | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [dialog, setDialog] = useState<"create" | { rename: Org } | { remove: Org } | null>(null);
  // The one-time owner claim the server just answered: shown in its dialog, kept nowhere else.
  const [claim, setClaim] = useState<OrgClaimed | null>(null);
  // The orgs this page deleted, read again until they are deleted.
  const [watching, setWatching] = useState<string[]>([]);
  const filters: OrgFilters = { ...(state && { state }), ...(origin && { origin }) };
  const reload = () => setReads((n) => n + 1);
  // Moves with every first-page read, so a Load more answer for the list it replaced is dropped.
  const generation = useRef(0);

  useAbortableEffect(
    (signal, live) => {
      if (!allowed) return;
      generation.current += 1;
      setRefreshing(true);
      listOrgs(filters, "", signal)
        .then((page) => {
          if (!live()) return;
          setList(page);
          setError(null);
        })
        .catch((e) => live() && setError(e))
        .finally(() => live() && setRefreshing(false));
    },
    [allowed, state, origin, reads],
  );

  // A row the server answered, put in place of the one listed, without its claim.
  const put = (org: Org) =>
    setList((cur) => cur && { ...cur, orgs: cur.orgs.map((r) => (r.name === org.name ? withoutClaim(org) : r)) });
  const reread = async (name: string): Promise<Org | null> => {
    try {
      const org = await getOrg(name);
      put(org);
      return org;
    } catch {
      reload();
      return null;
    }
  };

  useVisiblePoll(
    () => {
      for (const name of watching) {
        getOrg(name)
          .then((org) => {
            put(org);
            if (org.state !== "deleting") setWatching((w) => w.filter((n) => n !== name));
          })
          .catch(() => {
            /* read again at the next tick */
          });
      }
    },
    POLL_MS,
    watching.length > 0,
  );

  if (!allowed) {
    return (
      <PageContainer>
        <EmptyState
          icon="secure"
          title="Platform admins only"
          description="The org directory lists and changes every org on this deployment, so only a platform admin token on a deployment that requires sign-in may open it."
        />
      </PageContainer>
    );
  }

  const rows = list?.orgs ?? null;
  const cursor = list?.next_cursor ?? "";
  const loadMore = () => {
    const at = generation.current;
    setLoadingMore(true);
    listOrgs(filters, cursor)
      .then((page) => {
        // Added only to the read the cursor came from: a refresh or a filter replaced it.
        setList((cur) =>
          cur && generation.current === at && cur.next_cursor === cursor
            ? { orgs: [...cur.orgs, ...page.orgs], next_cursor: page.next_cursor }
            : cur,
        );
      })
      .catch((e) => toastError("Loading more orgs failed", e, { read: true }))
      .finally(() => setLoadingMore(false));
  };

  // One change at the row's version. A stale version reads the row again and says so.
  const change = async (org: Org, what: OrgChange, failed: string): Promise<OrgClaimed | null> => {
    try {
      const answer = await updateOrg(org, what);
      put(answer);
      return answer;
    } catch (e) {
      if (staleVersion(e)) {
        await reread(org.name);
        toastErrorLine(`${org.name} changed since it was read, and now shows as it is. Check it and try again.`, e);
      } else {
        toastError(failed, e);
      }
      return null;
    }
  };
  const suspend = async (org: Org) => {
    const ok = await confirmAction({
      title: `Suspend ${org.name}?`,
      message: "Every call, worker pass and sign-in in the org is refused until it is reactivated. Nothing is deleted.",
      confirmLabel: "Suspend",
      danger: true,
    });
    if (ok && (await change(org, { state: "suspended" }, "Suspend failed"))) toast(`Suspended ${org.name}`, "ok");
  };
  const reactivate = async (org: Org) => {
    const ok = await confirmAction({
      title: `Reactivate ${org.name}?`,
      message: "The org serves again: its calls, workers and sign-ins resume.",
      confirmLabel: "Reactivate",
    });
    if (ok && (await change(org, { state: "active" }, "Reactivate failed"))) toast(`Reactivated ${org.name}`, "ok");
  };
  const reissue = async (org: Org) => {
    const ok = await confirmAction({
      title: `Issue a new owner claim for ${org.name}?`,
      message: org.claimed_at
        ? "The org is claimed, so whoever redeems the new claim becomes one more org admin. It replaces any claim not yet redeemed."
        : "It replaces any claim not yet redeemed.",
      confirmLabel: "Issue claim",
    });
    if (!ok) return;
    const answer = await change(org, { reissue_owner_claim: true }, "Issuing a claim failed");
    if (answer?.owner_claim) setClaim(answer);
  };

  const someCell = (rows ?? []).some((r) => r.cell);
  const filtered = state !== "" || origin !== "";
  const own = whoami?.org;
  let body: ReactNode;
  if (error && rows === null) {
    body = <ListState kind="error" things="orgs" error={error} onRetry={reload} />;
  } else if (rows !== null && rows.length === 0 && filtered) {
    body = (
      <ListState
        kind="filtered"
        things="orgs"
        onClear={() => {
          setState("");
          setOrigin("");
        }}
      />
    );
  } else if (rows !== null && rows.length === 0) {
    body = (
      <ListState
        kind="empty"
        icon="building"
        title="No orgs yet"
        description="An org is listed here once someone signs up for one, the deployment's configuration names it, or a platform admin creates it."
        action={{ label: "Create org", onClick: () => setDialog("create") }}
      />
    );
  } else {
    body = (
      <>
        <Table
          aria-label="Orgs"
          aria-busy={rows === null || refreshing || undefined}
          noDataMessage={rows === null ? <TableSkeleton label="Loading orgs" /> : undefined}
          size="sm"
          headers={[
            { label: "Name" },
            { label: "Display name" },
            { label: "State", width: "110px" },
            { label: "Origin", width: "130px" },
            ...(someCell ? [{ label: "Cell", width: "110px" }] : []),
            { label: "Owner claim", width: "170px" },
            { label: <span className="sr-only">Actions</span>, width: "56px" },
          ]}
          rows={(rows ?? []).map((o) => {
            const actions: RowMenuItem[] = [];
            if (o.state === "active" || o.state === "suspended") {
              actions.push(
                { label: "Edit display name", icon: "pencil", onSelect: () => setDialog({ rename: o }) },
                { label: "Issue owner claim", icon: "key", onSelect: () => void reissue(o) },
              );
            }
            if (o.state === "active") {
              actions.push({
                label: "Suspend",
                icon: "pause",
                danger: true,
                // The server refuses it: the token's own calls would be refused, the
                // reactivation too.
                reason: o.name === own ? "Your token acts in this org; suspend it with a token of another org." : null,
                onSelect: () => void suspend(o),
              });
            }
            if (o.state === "suspended") {
              actions.push(
                { label: "Reactivate", icon: "play", onSelect: () => void reactivate(o) },
                { label: "Delete", icon: "trash", danger: true, onSelect: () => setDialog({ remove: o }) },
              );
            }
            return {
              id: o.name,
              items: [
                { label: <span className="font-mono text-xs">{o.name}</span> },
                { label: o.display_name || "—" },
                { label: <Badge text={o.state} state={STATE_BADGE[o.state] ?? "neutral"} size="sm" /> },
                { label: ORIGINS[o.origin as OrgOrigin] ?? o.origin },
                ...(someCell ? [{ label: o.cell ? <span className="font-mono text-xs">{o.cell}</span> : "—" }] : []),
                { label: claimWords(o) },
                { label: actions.length > 0 ? <RowMenu name={o.name} items={actions} /> : null },
              ],
            };
          })}
        />
        {cursor && (
          <div className="mt-4 flex justify-center">
            <BusyButton type="secondary" htmlType="button" busy={loadingMore} onClick={loadMore}>
              Load more
            </BusyButton>
          </div>
        )}
      </>
    );
  }

  const count =
    rows !== null && rows.length > 0
      ? `${rows.length.toLocaleString()} ${rows.length === 1 ? "org" : "orgs"}${cursor ? ", more to load" : ""}`
      : undefined;
  const empty = rows !== null && rows.length === 0 && !filtered && !error;

  return (
    <PageContainer>
      <div className="mb-6">
        <PageHeader
          title="Orgs"
          description="Every org on this deployment: create one, suspend or reactivate it, give it a new owner claim, or delete a suspended one."
          actions={
            <span className="inline-flex gap-2">
              <BusyButton type="secondary" htmlType="button" iconLeft="refresh" onClick={reload} busy={refreshing}>
                Refresh
              </BusyButton>
              {!empty && (
                <Button type="primary" htmlType="button" onClick={() => setDialog("create")}>
                  Create org
                </Button>
              )}
            </span>
          }
        />
      </div>
      <ListToolbar label="Filters and count" search={false} count={count}>
        <Select
          value={state || ALL}
          onSelect={(v) => setState(v === ALL ? "" : (v as OrgState))}
          triggerProps={{ "aria-label": "Filter orgs by state" }}
          className="w-40 shrink-0"
        >
          <Select.Item value={ALL}>Every state</Select.Item>
          {Object.entries(STATES).map(([value, label]) => (
            <Select.Item key={value} value={value}>
              {label}
            </Select.Item>
          ))}
        </Select>
        <Select
          value={origin || ALL}
          onSelect={(v) => setOrigin(v === ALL ? "" : (v as OrgOrigin))}
          triggerProps={{ "aria-label": "Filter orgs by origin" }}
          className="w-44 shrink-0"
        >
          <Select.Item value={ALL}>Every origin</Select.Item>
          {Object.entries(ORIGINS).map(([value, label]) => (
            <Select.Item key={value} value={value}>
              {label}
            </Select.Item>
          ))}
        </Select>
      </ListToolbar>
      {!!error && rows !== null && <Alert role="alert" state="danger" text={humanizeError(error, { read: true })} />}
      {body}
      {dialog === "create" && (
        <CreateDialog
          onClose={() => setDialog(null)}
          onCreated={(org) => {
            setDialog(null);
            reload();
            if (org.owner_claim) setClaim(org);
            // A resent create answers the org it made, with no claim once that one is spent.
            else
              toast(
                `${org.name} was created before; issue a new owner claim from its row if its owner needs one`,
                "ok",
              );
          }}
        />
      )}
      {dialog !== null && dialog !== "create" && "rename" in dialog && (
        <RenameDialog
          org={dialog.rename}
          reread={reread}
          onClose={() => setDialog(null)}
          onSaved={(org) => {
            setDialog(null);
            put(org);
            toast(`Renamed ${org.name}`, "ok");
          }}
        />
      )}
      {dialog !== null && dialog !== "create" && "remove" in dialog && (
        <DeleteDialog
          org={dialog.remove}
          onClose={() => setDialog(null)}
          onDeleted={(org) => {
            setDialog(null);
            put(org);
            if (org.state === "deleting") setWatching((w) => [...w.filter((n) => n !== org.name), org.name]);
            toast(`Deleting ${org.name}: its rows are being erased`, "ok");
          }}
        />
      )}
      {claim && <ClaimDialog claim={claim} onClose={() => setClaim(null)} />}
    </PageContainer>
  );
}

function CreateDialog({ onClose, onCreated }: { onClose: () => void; onCreated: (org: OrgClaimed) => void }) {
  const [name, setName] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refusal = name ? orgNameRefusal(name) : null;
  const submit = async () => {
    if (!name || refusal) return;
    setBusy(true);
    setError(null);
    try {
      onCreated(await createOrg(name, displayName.trim()));
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal open onOpenChange={(v) => !v && !busy && onClose()} title="Create org" className="w-full max-w-[520px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            The org is active at once. Its owner becomes its first org admin with the one-time claim shown next.
          </p>
          <TextField
            id="org-create-name"
            label="Name (lowercase letters, digits and hyphens)"
            value={name}
            onChange={setName}
            maxLength={63}
            {...fieldError("org-create-name-error", refusal)}
          />
          <TextField
            id="org-create-display"
            label="Display name (optional)"
            value={displayName}
            onChange={setDisplayName}
            maxLength={200}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || !name || !!refusal} loading={busy}>
            Create
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

function RenameDialog({
  org,
  reread,
  onSaved,
  onClose,
}: {
  org: Org;
  reread: (name: string) => Promise<Org | null>;
  onSaved: (org: Org) => void;
  onClose: () => void;
}) {
  // The row the save names the version of: read again when it changed meanwhile.
  const [row, setRow] = useState(org);
  const [displayName, setDisplayName] = useState(org.display_name);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const shown = displayName.trim();
  const submit = async () => {
    if (!shown) return;
    setBusy(true);
    setError(null);
    try {
      onSaved(await updateOrg(row, { display_name: shown }));
    } catch (e) {
      if (staleVersion(e)) {
        const fresh = await reread(row.name);
        if (fresh) setRow(fresh);
        setError(
          fresh
            ? `${row.name} changed since it was read; its display name is now "${fresh.display_name}". Save again to apply yours.`
            : `${row.name} changed since it was read. Close this and open it again from the list.`,
        );
      } else {
        setError(humanizeError(e));
      }
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Edit ${org.name}`}
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <TextField
            id="org-display-name"
            label="Display name"
            value={displayName}
            onChange={setDisplayName}
            maxLength={200}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || !shown} loading={busy}>
            Save
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

function DeleteDialog({ org, onClose, onDeleted }: { org: Org; onClose: () => void; onDeleted: (org: Org) => void }) {
  const [typed, setTyped] = useState("");
  const [immediate, setImmediate] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = typed === org.name && (!immediate || reason.trim() !== "") && !busy;
  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      onDeleted(await deleteOrg(org.name, immediate, reason.trim()));
    } catch (e) {
      const from = e instanceof ApiError && e.code === "ORG_DELETE_GRACE" ? String(e.detail.deletable_at ?? "") : "";
      setError(
        from
          ? `${org.name} was suspended less than the deployment's grace ago. Delete it after ${listTimeTitle(from)}, or now with "Delete now" and a reason.`
          : humanizeError(e),
      );
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Delete ${org.name}`}
      className="w-full max-w-[560px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Every row of the org is erased: its memories, documents, code indexes, accounts and grants. The deletion
            cannot be undone, and the org's name is never given to another org. The audit trail is kept.
          </p>
          <TextField id="org-delete-confirm" label={`Type ${org.name} to confirm`} value={typed} onChange={setTyped} />
          <Checkbox
            label="Delete now, before the grace after its suspension ends"
            checked={immediate}
            onCheckedChange={(x) => setImmediate(x === true)}
          />
          <TextAreaField
            id="org-delete-reason"
            label={immediate ? "Reason (kept in the audit log)" : "Reason (optional, kept in the audit log)"}
            value={reason}
            onChange={setReason}
            rows={2}
            maxLength={500}
          />
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="danger" htmlType="submit" disabled={!ready} loading={busy}>
            Delete org
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** The one-time owner claim: shown while this dialog is open and kept nowhere, so closing
 *  it is the last time the page has it. */
function ClaimDialog({ claim, onClose }: { claim: OrgClaimed; onClose: () => void }) {
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={`Owner claim for ${claim.name}`}
      className="w-full max-w-[600px]"
    >
      <div className="space-y-4">
        <Alert
          state="warning"
          text={
            <>
              <strong>Shown once.</strong> Copy the claim now; closing this dialog leaves no copy of it here.
            </>
          }
        />
        <p className="text-sm text-text-muted leading-relaxed">
          Send it to the org's owner privately. They open the claim page, enter the org and the claim, and become its
          first org admin
          {claim.owner_claim_expires_at && (
            <>
              {" "}
              before it expires <ListTime time={claim.owner_claim_expires_at} />
            </>
          )}
          .
        </p>
        <code className="block break-all rounded-lg bg-surface-2 p-3 font-mono text-xs">{claim.owner_claim}</code>
        <CopyButton text={claim.owner_claim} label="Copy claim" ariaLabel="Copy the owner claim" />
        {claim.claim_url && (
          <p className="text-sm">
            Claim page: <span className="font-mono text-xs break-all">{claim.claim_url}</span>
          </p>
        )}
      </div>
      <ModalFooter>
        <Button type="primary" htmlType="button" onClick={onClose}>
          Done
        </Button>
      </ModalFooter>
    </Modal>
  );
}
