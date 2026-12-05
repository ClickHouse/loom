import { useEffect, useState } from "react";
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

function kept(): InviteLink | null {
  try {
    const v = JSON.parse(sessionStorage.getItem(INVITE_LINK) ?? "null") as Partial<InviteLink> | null;
    if (v && typeof v.secret === "string" && typeof v.org === "string" && typeof v.namespace === "string") {
      return { secret: v.secret, org: v.org, namespace: v.namespace };
    }
  } catch {
    /* unreadable or no session storage */
  }
  return null;
}

function stashed(): InviteLink | null {
  // An address opened signed in, or after a password sign-in, still carries it.
  return takeInviteLink() ?? kept();
}

/** Forget `secret`'s link, and not one pasted since. */
function drop(secret: string): void {
  if (kept()?.secret !== secret) return;
  try {
    sessionStorage.removeItem(INVITE_LINK);
  } catch {
    /* no session storage: nothing was kept */
  }
}

/** The invitation link this tab opened, for the signed-in person to accept. */
export function InvitationCard() {
  const [link, setLink] = useState(stashed);
  // Each keyed by the link's secret: an answer about one link says nothing of one pasted since.
  const [error, setError] = useState<{ secret: string; text: string } | null>(null);
  // The server refused the link: RESOURCE_NOT_FOUND when it is used, cancelled or expired,
  // VALIDATION_FAILED when this account cannot accept it. Only Close is left.
  const [refusedSecret, setRefusedSecret] = useState<string | null>(null);
  const [busySecret, setBusySecret] = useState<string | null>(null);
  const identity = useStore((s) => s.identity);
  const setIdentity = useStore((s) => s.setIdentity);
  const navigate = useStore((s) => s.navigate);
  // A link pasted into a tab already on this page changes only the fragment. Only a link
  // the address carries now: one Not now set aside stays aside.
  useEffect(() => {
    const opened = () => {
      const next = takeInviteLink();
      if (next) setLink(next);
    };
    window.addEventListener("hashchange", opened);
    return () => window.removeEventListener("hashchange", opened);
  }, []);
  if (!link) return null;

  const refused = refusedSecret === link.secret;
  const shownError = error?.secret === link.secret ? error.text : null;
  // A link to another org is accepted only signed in there: the server refuses it here.
  const elsewhere = Boolean(identity && identity.org !== link.org);
  const close = () => {
    drop(link.secret);
    setLink(null);
  };
  const accept = async () => {
    const current = link;
    setBusySecret(current.secret);
    setError(null);
    try {
      const out = await acceptInvite(current, current.secret);
      drop(current.secret);
      setLink((shown) => (shown?.secret === current.secret ? null : shown));
      toast(`Joined ${out.namespace} as ${out.role}`, "ok");
      invalidateShared("mine:");
      // A collection opens in the Library; a namespace becomes the one in use.
      if (isCollectionName(out.namespace)) navigate("knowledge", { query: { collection: out.namespace } });
      else if (identity && identity.org === current.org) {
        setIdentity({ ...identity, namespace: out.namespace });
        setSavedNamespace(out.namespace);
      }
    } catch (e) {
      // Only the server's refusal of the link drops it: an ended session, a rate limit or a
      // replica that does not serve the op yet keeps it for a retry.
      if (e instanceof ApiError && (e.code === "RESOURCE_NOT_FOUND" || e.code === "VALIDATION_FAILED")) {
        drop(current.secret);
        setRefusedSecret(current.secret);
      }
      setError({ secret: current.secret, text: humanizeError(e) });
    } finally {
      // The card stays mounted after an accept, and the next pasted link reuses it.
      setBusySecret((s) => (s === current.secret ? null : s));
    }
  };

  return (
    <section aria-label="Invitation" className="mb-4 max-w-2xl space-y-3 rounded-xl border border-border p-4">
      <p className="text-sm">
        You're invited to <code className="code-inline">{link.namespace}</code>
        {elsewhere ? ` in ${link.org}. Sign in to ${link.org} to accept it.` : "."}
        {elsewhere ? "" : " Accepting gives the account you're signed in as the role the invitation names."}
      </p>
      {shownError && <Alert state="danger" size="small" text={shownError} />}
      <div className="flex justify-end gap-2">
        {/* Not now keeps the link in this tab, so the card is back on the next visit. */}
        <Button type="secondary" htmlType="button" onClick={refused || elsewhere ? close : () => setLink(null)}>
          {refused || elsewhere ? "Close" : "Not now"}
        </Button>
        {!refused && !elsewhere && (
          <Button type="primary" htmlType="button" loading={busySecret === link.secret} onClick={() => void accept()}>
            Accept invitation
          </Button>
        )}
      </div>
    </section>
  );
}
