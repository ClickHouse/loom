import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { arriveAt } from "../lib/place";
import { hasPlatformAdminClaim } from "../lib/role";
import { useStore } from "../lib/state";
import { PageContainer } from "../layout/PageContainer";
import { EmptyState } from "./EmptyState";
import { PageHeader } from "./ui";

/** Keep namespace views unmounted until access is known, so they issue no reads. */
export function NamespaceNoAccess({ namespace }: { namespace: string }) {
  const identity = useStore((s) => s.identity);
  const unchecked = useStore((s) => s.myNamespaces === null);
  const pending = useStore((s) => !!s.myNamespaces?.some((m) => m.namespace === namespace && m.status === "pending"));
  const setIdentity = useStore((s) => s.setIdentity);
  const setView = useStore((s) => s.setView);
  const openNamespacePicker = useStore((s) => s.openNamespacePicker);
  const current = identity?.namespace ?? "";
  // A platform admin is denied only a namespace namespace.get does not find live or
  // refuses, such as a restricted one that is not a repository (App's boot).
  const platform = useStore((s) => hasPlatformAdminClaim(s.whoami));

  // Only the platform admin's page has nothing to wait for.
  const waiting = unchecked || pending || !platform;
  const why = unchecked
    ? "Loom could not read your memberships just now."
    : pending
      ? "It opens once one of its admins approves your request."
      : platform
        ? "Check the name. A restricted namespace other than a repository also needs a grant and a token that names it."
        : "Ask one of its admins for a grant, or join a public namespace from the namespace picker.";
  return (
    <PageContainer>
      <PageHeader title={unchecked ? `Couldn't check your access to ${namespace}` : `No access to ${namespace}`} />
      <EmptyState
        icon={unchecked ? "warning" : pending ? "clock" : "lock"}
        title={
          unchecked
            ? "Try again in a moment"
            : pending
              ? "Your request to join is waiting for approval"
              : platform
                ? "Loom finds no namespace by this name that your role reaches"
                : "Your account cannot read this namespace"
        }
        description={current ? `${why} ${waiting ? "Until then you" : "You"} can keep working in ${current}.` : why}
        action={
          unchecked || (identity && current)
            ? undefined
            : { label: "Find public namespaces to join", onClick: () => setView("browse") }
        }
      >
        {(unchecked || (identity && current)) && (
          <div className="mt-6 flex flex-wrap justify-center gap-2">
            {unchecked && (
              <Button type="primary" htmlType="button" onClick={() => window.location.reload()}>
                Retry
              </Button>
            )}
            {identity && current && (
              <Button
                type={unchecked ? "secondary" : "primary"}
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
