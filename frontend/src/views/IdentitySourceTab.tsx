import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  clearOrgIdentitySource,
  getOrgIdentitySource,
  setOrgIdentitySource,
  type OrgIdentitySource,
} from "../api/orgIdentity";
import { useIdentity } from "../lib/state";
import { useAbortableEffect } from "../lib/hooks";
import { ApiError } from "../lib/errors";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { ListState } from "../components/ui/ListState";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { SkeletonText } from "../components/Skeleton";
import { ListTime, LoadingSkeleton, MetaList, MetaRow, Panel, SectionHeading, fieldError } from "../components/ui";

/**
 * The org's identity source, for an org admin: the one assigned source whose identity turns
 * load the org's directory. A source that declares org group evidence reads each group's
 * members from it, and each person's other directory addresses become verified aliases.
 */
export function IdentitySourceTab() {
  const identity = useIdentity();
  const [state, setState] = useState<OrgIdentitySource | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      getOrgIdentitySource(identity.org, { signal })
        .then((s) => live() && setState(s))
        .catch((e) => live() && setError(e));
    },
    [reload],
  );

  const clear = async () => {
    if (!state?.name) return;
    const ok = await confirmAction({
      title: `Clear ${state.name} as the identity source of ${identity.org}?`,
      message:
        "The memberships, directory aliases and people it loaded are retired before the change answers. Group entries that resolve through the org's directory admit nobody until another source is set and completes a turn.",
      confirmLabel: "Clear",
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      setState(await clearOrgIdentitySource(identity.org));
      toast(`${identity.org} has no identity source`, "ok");
    } catch (e) {
      toastError("Clear failed", e);
    } finally {
      setBusy(false);
    }
  };

  const designated = !!state?.name;
  return (
    <Panel>
      <SectionHeading
        label="Org identity source"
        level={2}
        caption="The source whose users and groups are the org's directory: sources that declare org group evidence resolve their group entries through it."
      />
      {!!error && (
        <ListState kind="error" things="the identity source" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && state === null && (
        <LoadingSkeleton label="Loading the identity source">
          <SkeletonText lines={2} />
        </LoadingSkeleton>
      )}
      {state && (
        <div className="mt-3 space-y-3">
          {designated ? (
            <MetaList>
              <MetaRow label="Source" mono>
                {state.namespace} / {state.name}
              </MetaRow>
              <MetaRow label="Last complete turn">
                {state.last_complete_turn_at ? <ListTime time={state.last_complete_turn_at} /> : "None yet"}
              </MetaRow>
              {!!state.kept_out && <MetaRow label="Kept out">{state.kept_out} addresses an erasure keeps out</MetaRow>}
              {!!state.depth_cut && (
                <MetaRow label="Cut by depth" tone="warn">
                  {state.depth_cut} links between nested groups cut at the depth bound
                </MetaRow>
              )}
              {!!state.cycle_cut && (
                <MetaRow label="Cut as cycles" tone="warn">
                  {state.cycle_cut} cycles of nested groups cut
                </MetaRow>
              )}
            </MetaList>
          ) : (
            <p className="m-0 text-sm text-text-muted">No source is designated.</p>
          )}
          <div className="flex justify-end gap-2">
            {designated && (
              <Button type="secondary" htmlType="button" disabled={busy} onClick={() => void clear()}>
                Clear
              </Button>
            )}
            <Button type="primary" htmlType="button" disabled={busy} onClick={() => setEditing(true)}>
              {designated ? "Replace…" : "Set…"}
            </Button>
          </div>
        </div>
      )}
      {editing && (
        <SetSourceDialog
          onClose={() => setEditing(false)}
          onSet={(s) => {
            setState(s);
            setEditing(false);
          }}
        />
      )}
    </Panel>
  );
}

/** The refusal shown under the source's name: one that names no source, or a source that
 *  streams no users and groups; null for any other, which a toast reports. */
function nameError(e: unknown, namespace: string, name: string): string | null {
  if (!(e instanceof ApiError)) return null;
  if (e.code === "SOURCE_NOT_FOUND") return `No source named ${name} in ${namespace}.`;
  if (e.detail.reason === "identity_stream_off")
    return "This source does not stream its users and groups: turn on its identity stream first.";
  return null;
}

function SetSourceDialog({ onClose, onSet }: { onClose: () => void; onSet: (s: OrgIdentitySource) => void }) {
  const identity = useIdentity();
  const [namespace, setNamespace] = useState(identity.namespace ?? "");
  const [name, setName] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const save = async () => {
    const ns = namespace.trim();
    const source = name.trim();
    setBusy(true);
    setError(null);
    try {
      const s = await setOrgIdentitySource(identity.org, ns, source);
      toast(`${source} is the identity source of ${identity.org}`, "ok");
      onSet(s);
    } catch (e) {
      const shown = nameError(e, ns, source);
      if (shown) setError(shown);
      else toastError("Set failed", e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(v) => {
        if (!v) onClose();
      }}
      title="Set the org identity source"
      description="An assigned source with its identity stream on. Its first complete turn replaces what another source loaded."
      className="max-w-[520px] w-full"
    >
      <div className="space-y-3">
        <TextField id="identity-source-namespace" label="Collection" value={namespace} onChange={setNamespace} />
        <TextField
          id="identity-source-name"
          label="Source name"
          value={name}
          onChange={(v) => {
            setName(v);
            setError(null);
          }}
          {...fieldError("identity-source-name-error", error)}
        />
      </div>
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Cancel
        </Button>
        <Button
          type="primary"
          htmlType="button"
          loading={busy}
          disabled={busy || !namespace.trim() || !name.trim()}
          onClick={() => void save()}
        >
          Set
        </Button>
      </ModalFooter>
    </Modal>
  );
}
