import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { setSavedNamespace } from "../api";
import { acceptInvite } from "../api/invites";
import { Alert } from "../components/ui";
import { toast } from "../components/Toast";
import { INVITE_LINK, type InviteLink, takeInviteLink } from "../lib/inviteLink";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { isCollectionName } from "../lib/namespace";
import { invalidateShared } from "../lib/sharedReads";
import { useStore } from "../lib/state";

function stashed(): InviteLink | null {
  // An address opened signed in, or after a password sign-in, still carries it.
  takeInviteLink();
  try {
    const v = JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null") as Partial<InviteLink> | null;
    if (v && typeof v.secret === "string" && typeof v.org === "string" && typeof v.namespace === "string") {
      return { secret: v.secret, org: v.org, namespace: v.namespace };
    }
  } catch {
    /* unreadable: no invitation */
  }
  return null;
}

function drop(): void {
  try {
    sessionStorage.removeItem(INVITE_LINK);
  } catch {
    /* no session storage: nothing was kept */
  }
}

/** The invitation link this tab opened (`lib/inviteLink.ts` keeps it through a single sign-on), for the
 *  signed-in person to accept. */
export function InvitationCard() {
  const [link, setLink] = useState(stashed);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // The server refused the link (used, cancelled, expired, or for another org): only Close is left.
  const [refused, setRefused] = useState(false);
  const identity = useStore((s) => s.identity);
  const setIdentity = useStore((s) => s.setIdentity);
  const navigate = useStore((s) => s.navigate);
  if (!link) return null;

  const close = () => {
    drop();
    setLink(null);
  };
  const accept = async () => {
    setBusy(true);
    setError(null);
    try {
      const out = await acceptInvite(link, link.secret);
      close();
      toast(`You're a ${out.role} on ${out.namespace}`, "ok");
      invalidateShared("mine:");
      // A collection opens in the Library; a namespace becomes the one in use.
      if (isCollectionName(out.namespace)) navigate("knowledge", { query: { collection: out.namespace } });
      else if (identity && identity.org === link.org) {
        setIdentity({ ...identity, namespace: out.namespace });
        setSavedNamespace(out.namespace);
      }
    } catch (e) {
      if (e instanceof ApiError && e.status >= 400 && e.status < 500) {
        drop();
        setRefused(true);
      }
      setError(humanizeError(e));
      setBusy(false);
    }
  };

  return (
    <section aria-label="Invitation" className="mb-4 max-w-2xl space-y-3 rounded-xl border border-border p-4">
      <p className="text-sm">
        You're invited to <code className="code-inline">{link.namespace}</code>
        {identity && identity.org !== link.org ? ` in ${link.org}` : ""}. Accepting gives the account you're signed in
        as the role the invitation names.
      </p>
      {error && <Alert state="danger" size="small" text={error} />}
      <div className="flex justify-end gap-2">
        <Button type="secondary" htmlType="button" onClick={close}>
          {refused ? "Close" : "Not now"}
        </Button>
        {!refused && (
          <Button type="primary" htmlType="button" loading={busy} onClick={() => void accept()}>
            Accept invitation
          </Button>
        )}
      </div>
    </section>
  );
}
