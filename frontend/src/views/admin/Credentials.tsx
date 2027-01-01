/**
 * Users → Credentials: every stored credential the caller answers for, cut to its view,
 * with each one's owner, holder, verified scope, last verification, age and uses, and how
 * it goes. The org's list is an admin's on a token of that org (`credentials.list` asks
 * admin); a platform admin lists the deployment's own (`/v1/admin/credentials.list`), and
 * one with no admin role, or in an org it opened, that alone. Mounted only while its tab is
 * open, so the Users page's first paint reads nothing more.
 */
import { useRef, useState } from "react";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { listCredentials, type CredentialKind, type CredentialsList } from "../../api/credentials";
import { CredentialTable } from "../../components/CredentialRows";
import { ListState } from "../../components/ui/ListState";
import { BusyButton } from "../../components/ui/BusyButton";
import { toastError } from "../../components/Toast";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { KIND_LABEL } from "../../lib/credentialRemoval";
import { hasAdminClaim, hasPlatformAdminClaim } from "../../lib/role";
import type { WhoAmI } from "../../api";

type Scope = "org" | "deployment";
const ALL = "all";
const PAGE = 100;
const KINDS = Object.keys(KIND_LABEL) as CredentialKind[];

export const NOT_SERVED = "This server does not list stored credentials yet.";

export function Credentials({ org, whoami }: { org: string; whoami: WhoAmI | null }) {
  const platform = hasPlatformAdminClaim(whoami);
  // credentials.list takes ADMIN on a token of this org; platform_admin counts at no tenant
  // check, so a platform admin in an org it opened lists the deployment's alone.
  const orgList = hasAdminClaim(whoami) && whoami?.org === org;
  const [scope, setScope] = useState<Scope>(orgList ? "org" : "deployment");
  const [kind, setKind] = useState<string>(ALL);
  const [overdueOnly, setOverdueOnly] = useState(false);
  const [data, setData] = useState<CredentialsList | null>(null);
  // The age limit of the last answer: Overdue only stays on screen through its own read.
  const [maxAge, setMaxAge] = useState(0);
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [more, setMore] = useState(false);
  const [reads, setReads] = useState(0);
  // Counts the page-one reads: a later page belongs to the read it was asked in alone.
  const read = useRef(0);
  const query = () => ({
    scope,
    kinds: kind === ALL ? [] : [kind as CredentialKind],
    overdue_only: overdueOnly,
    limit: PAGE,
  });

  // A change of control reads page one again.
  useAbortableEffect(
    (signal, live) => {
      read.current += 1;
      setData(null);
      setError(null);
      listCredentials(org, query(), { signal }).then(
        (out) => {
          if (!live()) return;
          setData(out);
          setMaxAge(out.max_age_days);
          // With no age limit nothing is overdue, and the control goes: so does its filter,
          // which reads page one again.
          if (out.max_age_days === 0) setOverdueOnly(false);
        },
        (e: unknown) => {
          if (!live()) return;
          if (isOpAbsent(e)) setAbsent(true);
          else setError(e);
        },
      );
    },
    [org, scope, kind, overdueOnly, reads],
  );

  // The next rows are added only to the read they were asked in: a change of control in
  // the meantime started another, whose cursor can be the same text, since a cursor names
  // the last row and not the filters.
  const loadMore = async () => {
    const sent = data?.next_cursor;
    if (!sent) return;
    const asked = read.current;
    setMore(true);
    try {
      const out = await listCredentials(org, { ...query(), cursor: sent });
      if (read.current !== asked) return;
      setData((cur) => (cur ? { ...out, credentials: [...cur.credentials, ...out.credentials] } : cur));
    } catch (e) {
      toastError("Loading more credentials failed", e, { read: true });
    } finally {
      setMore(false);
    }
  };

  if (absent) return <p className="text-sm text-text-muted">{NOT_SERVED}</p>;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        {platform && orgList && (
          <ButtonGroup
            aria-label="Which credentials"
            selected={scope}
            onClick={(v: string) => setScope(v as Scope)}
            options={[
              { value: "org", label: "This org" },
              { value: "deployment", label: "Deployment" },
            ]}
          />
        )}
        <Select value={kind} onSelect={setKind} triggerProps={{ "aria-label": "Kind" }}>
          <Select.Item value={ALL}>All kinds</Select.Item>
          {KINDS.map((k) => (
            <Select.Item key={k} value={k}>
              {KIND_LABEL[k]}
            </Select.Item>
          ))}
        </Select>
        {maxAge > 0 && (
          <Checkbox label="Overdue only" checked={overdueOnly} onCheckedChange={(x) => setOverdueOnly(x === true)} />
        )}
      </div>
      {!!error && <ListState kind="error" things="credentials" error={error} onRetry={() => setReads((n) => n + 1)} />}
      {!error && data === null && <p className="text-sm text-text-muted">Loading credentials…</p>}
      {!error && data !== null && data.credentials.length === 0 && (
        <ListState kind="empty" icon="secure" title="No stored credentials" />
      )}
      {!error && data !== null && data.credentials.length > 0 && (
        <>
          <CredentialTable rows={data.credentials} usesNote={data.uses_note} label="Stored credentials" linkHolders />
          {data.next_cursor && (
            <BusyButton type="secondary" htmlType="button" busy={more} onClick={() => void loadMore()}>
              Load more
            </BusyButton>
          )}
        </>
      )}
    </div>
  );
}
