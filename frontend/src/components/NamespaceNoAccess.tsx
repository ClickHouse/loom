import { Button } from "@clickhouse/click-ui/Button";
import { useState } from "react";
import type { MineRows } from "../api";
import { recoverMemberships } from "../lib/recoverMemberships";
import { forgetUnreadRoles } from "../lib/sharedReads";
import { BusyButton } from "./ui/BusyButton";
import { Link } from "@clickhouse/click-ui/Link";
import { arriveAt } from "../lib/place";
import { canAdministerOrgs, heldRole, rolePerRow } from "../lib/role";
import { useStore } from "../lib/state";
import { PageContainer } from "../layout/PageContainer";
import { EmptyState } from "./EmptyState";
import { PageHeader } from "./ui";

/** Keep namespace views unmounted until access is known, so they issue no reads. */
export function NamespaceNoAccess({ namespace }: { namespace: string }) {
  const identity = useStore((s) => s.identity);
  // A token of org `*` reads every org's namespaces over the API, but the page opens its own
  // space `*`, which holds no org's: the next step is the org, which no retry or grant gives.
  const orgFree = identity?.org === "*";
  const platform = useStore((s) => canAdministerOrgs(s.whoami));
  const unchecked = useStore((s) => {
    if (orgFree) return false;
    const rows: MineRows | null = s.myNamespaces;
    if (!rows || rows.listUnread || rows.reachUnread === namespace) return true;
    const row = rows.find((m) => m.namespace === namespace);
    // An unread claim cannot override the refusal from namespace.get.
    if (s.reachRefused === namespace && row?.role === "jwt") return false;
    if (
      !rows.token_roles_read &&
      !row?.token_role &&
      rows.denied?.has(namespace) &&
      row?.status === "active" &&
      !row.added
    )
      return true;
    return (
      !!s.whoami &&
      rolePerRow(s.whoami) &&
      row?.status === "active" &&
      !row.added &&
      heldRole(s.whoami, s.myNamespaces, namespace) === null
    );
  });
  const pending = useStore((s) => !!s.myNamespaces?.some((m) => m.namespace === namespace && m.status === "pending"));
  const setIdentity = useStore((s) => s.setIdentity);
  const setView = useStore((s) => s.setView);
  const navigate = useStore((s) => s.navigate);
  const openNamespacePicker = useStore((s) => s.openNamespacePicker);
  const current = identity?.namespace ?? "";
  // Boot asked namespace.get for the link of a token that reads past its claim (`readsOrg`),
  // which found nothing live or refused it (a restricted namespace, or a repository past an
  // org admin's reach).
  const refused = useStore((s) => s.reachRefused === namespace);
  const granted = useStore((s) => {
    const row = s.myNamespaces?.find((m) => m.namespace === namespace);
    if (!s.whoami) return false;
    // A renewed token can reach the link without a direct grant.
    if (!row || row.added || row.status === "pending")
      return (
        !refused &&
        heldRole(s.whoami, s.myNamespaces, namespace) !== "none" &&
        s.reachedNamespaces.some((r) => r.namespace === namespace)
      );
    if (row.status !== "active") return false;
    if (refused && !row.token_role && row.role === "jwt") return false;
    const role = heldRole(s.whoami, s.myNamespaces, namespace);
    return role !== null && role !== "none";
  });
  const [checking, setChecking] = useState(false);
  const ready = granted && !orgFree && !!identity && !unchecked;
  async function openOrRetry() {
    if (ready && identity) {
      // Reuse the checked grant limit and the exact object named in the URL.
      const { bootIdentity, bootView, view } = useStore.getState();
      bootIdentity({ ...identity, namespace }, null, namespace);
      bootView(view);
      arriveAt();
      return;
    }
    const rows: MineRows | null = useStore.getState().myNamespaces;
    if (
      !identity ||
      (!refused && !rows?.listUnread && rows?.reachUnread !== namespace && !rows?.denied?.has(namespace))
    )
      return window.location.reload();
    setChecking(true);
    try {
      forgetUnreadRoles(identity.org);
      await recoverMemberships(identity.org);
    } catch {
      // The failed list still offers Retry.
    } finally {
      setChecking(false);
    }
  }
  const reopen = unchecked || ready;
  const copy = ready
    ? {
        title: "You can open the original link",
        why: "Loom confirmed your access. Open the link to return to the page you requested.",
        lead: "You",
      }
    : orgFree
      ? {
          title: "This token is of org *, not of one org",
          why: `It works across orgs over the API, but the dashboard opens one org at a time. ${
            platform
              ? `Open the org that holds ${namespace} from Admin → Orgs, with Open in dashboard.`
              : `To open ${namespace}, sign in, or use a token, of the org that holds it.`
          }`,
          lead: "Until then you",
        }
      : unchecked
        ? {
            title: "Try again in a moment",
            why: "Loom could not read your memberships just now.",
            lead: "Until then you",
          }
        : pending
          ? {
              title: "Your request to join is waiting for approval",
              why: "It opens once one of its admins approves your request.",
              lead: "Until then you",
            }
          : refused
            ? {
                title: "Loom finds no namespace by this name that your role reaches",
                why: "Check the name. A restricted namespace or a repository needs a grant: ask one of its admins.",
                lead: "You",
              }
            : {
                title: "Your account cannot read this namespace",
                why: "Ask one of its admins for a grant, or join a public namespace from the namespace picker.",
                lead: "Until then you",
              };
  return (
    <PageContainer>
      <PageHeader
        title={
          ready
            ? `Access to ${namespace}`
            : unchecked
              ? `Couldn't check your access to ${namespace}`
              : `No access to ${namespace}`
        }
      />
      <EmptyState
        icon={ready ? "check" : unchecked ? "warning" : pending ? "clock" : "lock"}
        title={copy.title}
        description={current ? `${copy.why} ${copy.lead} can keep working in ${current}.` : copy.why}
        action={
          reopen || orgFree || (identity && current)
            ? undefined
            : { label: "Find public namespaces to join", onClick: () => setView("browse") }
        }
      >
        {(reopen || (orgFree && platform) || (identity && current)) && (
          <div className="mt-6 flex flex-wrap justify-center gap-2">
            {reopen && (
              <BusyButton type="primary" htmlType="button" busy={checking} onClick={() => void openOrRetry()}>
                {checking ? "Checking access…" : ready ? "Open original link" : "Retry"}
              </BusyButton>
            )}
            {orgFree && platform && (
              <Button type="primary" htmlType="button" onClick={() => navigate("admin:orgs")}>
                Open Orgs
              </Button>
            )}
            {identity && current && (
              <Button
                type={reopen || (orgFree && platform) ? "secondary" : "primary"}
                htmlType="button"
                aria-label={`Continue in ${current}`}
                onClick={() => {
                  setIdentity(identity);
                  arriveAt();
                }}
              >
                Continue
              </Button>
            )}
          </div>
        )}
      </EmptyState>
      <p className="text-center text-sm text-text-muted">
        Or pick another namespace from the{" "}
        <Link component="button" type="button" onClick={() => openNamespacePicker(true)}>
          namespace picker
        </Link>{" "}
        in the header.
      </p>
    </PageContainer>
  );
}
