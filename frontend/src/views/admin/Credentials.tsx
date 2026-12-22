/**
 * Users → Credentials: every stored credential the caller answers for, cut to its view,
 * with each one's owner, holder, verified scope, last verification, age and uses, and how
 * it goes. For org and platform admins; a platform admin also lists the whole deployment's.
 * Mounted only while its tab is open, so the Users page's first paint reads nothing more.
 */
import { useState } from "react";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Select } from "@clickhouse/click-ui/Select";
import { listCredentials, type CredentialKind, type CredentialsList } from "../../api/credentials";
import { CredentialTable } from "../../components/CredentialRows";
import { ListState } from "../../components/ui/ListState";
import { BusyButton } from "../../components/ui/BusyButton";
import { useAbortableEffect } from "../../lib/hooks";
import { isOpAbsent } from "../../lib/opAbsent";
import { KIND_LABEL } from "../../lib/credentialRemoval";
import { hasPlatformAdminClaim } from "../../lib/role";
import type { WhoAmI } from "../../api";

type Scope = "org" | "deployment";
const ALL = "all";
const PAGE = 100;
const KINDS = Object.keys(KIND_LABEL) as CredentialKind[];

export const NOT_SERVED = "This server does not list stored credentials yet.";

export function Credentials({ org, whoami }: { org: string; whoami: WhoAmI | null }) {
  const platform = hasPlatformAdminClaim(whoami);
  const [scope, setScope] = useState<Scope>("org");
  const [kind, setKind] = useState<string>(ALL);
  const [overdueOnly, setOverdueOnly] = useState(false);
  const [data, setData] = useState<CredentialsList | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [absent, setAbsent] = useState(false);
  const [more, setMore] = useState(false);
  const [reads, setReads] = useState(0);
  const query = () => ({
    scope,
    kinds: kind === ALL ? [] : [kind as CredentialKind],
    overdue_only: overdueOnly,
    limit: PAGE,
  });

  // A change of control reads page one again.
  useAbortableEffect(
    (signal, live) => {
      setData(null);
      setError(null);
      listCredentials(org, query(), { signal }).then(
        (out) => live() && setData(out),
        (e: unknown) => {
          if (!live()) return;
          if (isOpAbsent(e)) setAbsent(true);
          else setError(e);
        },
      );
    },
    [org, scope, kind, overdueOnly, reads],
  );

  const loadMore = async () => {
    if (!data?.next_cursor) return;
    setMore(true);
    try {
      const out = await listCredentials(org, { ...query(), cursor: data.next_cursor });
      setData({ ...out, credentials: [...data.credentials, ...out.credentials] });
    } catch (e) {
      setError(e);
    } finally {
      setMore(false);
    }
  };

  if (absent) return <p className="text-sm text-text-muted">{NOT_SERVED}</p>;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-3">
        {platform && (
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
        {data !== null && data.max_age_days > 0 && (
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
          <CredentialTable rows={data.credentials} usesNote={data.uses_note} label="Stored credentials" />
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
