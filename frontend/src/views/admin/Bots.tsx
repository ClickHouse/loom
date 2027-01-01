/**
 * Users → Bots: each registered bot with its ceiling (the namespaces and roles it is
 * registered with), its flags as the server words them, its use, whether it answered people
 * it could not match to a Loom account, and in its detail what it acts as, its audience
 * groups, key, quota, what it reads as and its delegations. A public client (a client on a
 * person's device that holds no key) shows its client ID URL as text: the dashboard never
 * requests a third-party URL. An org admin reads its own org's bots and a platform admin
 * every org's. The server cuts the mappings, use, unmapped answers
 * and delegations to every reader's view, and the roles to an org admin's (a platform
 * admin's list every role the bot is registered with), with no mark of what it leaves out,
 * so the column of use reads "Use within your view" for every reader. Only a platform admin
 * sets a quota, disables a bot, sets whether it keeps contexts apart, and counts, for each
 * source that maps one of its identity labels, the principals it maps to and how many of the
 * source's copies each admits.
 */
import { Fragment, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import {
  adminDisableBot,
  adminListBots,
  previewBotReadsAs,
  type AdminBotRow,
  type AdminBotsPage,
  type BotReadsAsPreview,
  type BotReadsAsTarget,
  type WhoAmI,
} from "../../api";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { hasOrgAdminClaim, hasPlatformAdminClaim } from "../../lib/role";
import { useStore } from "../../lib/state";
import { usd } from "../../lib/usd";
import { toast, toastError } from "../../components/Toast";
import { confirmAction } from "../../components/ConfirmDialog";
import { CopyButton } from "../../components/CopyButton";
import { TableSkeleton } from "../../components/Skeleton";
import { BusyButton } from "../../components/ui/BusyButton";
import { ExternalLink } from "../../components/ui/ExternalLink";
import { ListState } from "../../components/ui/ListState";
import { TipTarget } from "../../components/ui/TipTarget";
import { docsUrl } from "../../lib/docsLinks";
import { KeepsContextsApart } from "./BotContexts";
import { BotDelegations } from "./BotDelegations";
import { BotGroupConsents } from "./BotGroupConsents";
import { BotQuotaCell } from "./BotQuota";

const DASH = "–";
const HEADERS = ["Bot", "Ceiling", "Flags", "Use within your view", "Status"];
const UNMAPPED_TIP = "Answers people it could not match to a Loom account, under its own access.";

export function Bots() {
  const whoami = useStore((s) => s.whoami);
  const platform = hasPlatformAdminClaim(whoami);
  const [page, setPage] = useState<AdminBotsPage | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      setRefreshing(true);
      adminListBots({ signal })
        .then((p) => {
          if (live()) setPage(p);
        })
        .catch((e) => {
          if (live()) setError(e);
        })
        .finally(() => {
          if (live()) setRefreshing(false);
        });
    },
    [reads],
  );
  const reload = () => setReads((n) => n + 1);

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        {platform ? (
          <RegisterCommand enforced={page?.bot_flags === "enforced"} />
        ) : (
          <p className="text-sm text-text-muted max-w-[72ch]">
            The bots registered in this org. A platform admin registers, disables and sets the quota of a bot.
          </p>
        )}
        <BusyButton type="secondary" htmlType="button" iconLeft="refresh" onClick={reload} busy={refreshing}>
          Refresh
        </BusyButton>
      </div>
      {!!error && <ListState kind="error" things="bots" error={refusal(error, whoami)} onRetry={reload} />}
      {!error && page === null && <TableSkeleton label="Loading bots" />}
      {!error && page !== null && page.bots.length === 0 && (
        <ListState
          kind="empty"
          icon="services"
          title={platform ? "No bots are registered." : "No bots are registered in this org."}
        />
      )}
      {!error && page !== null && page.bots.length > 0 && (
        <table className="native-table text-sm w-full" aria-label="Bots" aria-busy={refreshing || undefined}>
          <thead>
            <tr>
              {HEADERS.map((h) => (
                <th key={h} scope="col">
                  {h}
                </th>
              ))}
              <th scope="col">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {page.bots.map((bot) => (
              <BotRows key={`${bot.org}/${bot.name}`} bot={bot} page={page} platform={platform} onChanged={reload} />
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}

/** The words of a replica a release behind refusing an org admin the listing, which it serves
 *  to platform admins alone (`_verified_admin`, server/insights/app/admin_routes.py). */
const PLATFORM_ONLY = "requires the PLATFORM_ADMIN role";

/** A 403 to a reader who is neither admin, or to an org admin from a replica a release behind;
 *  any other failure as the server words it, such as an org that refuses the subject the
 *  token acts for, or one this cell does not hold. */
function refusal(error: unknown, whoami: WhoAmI | null): unknown {
  if (!(error instanceof ApiError) || error.status !== 403) return error;
  if (!hasOrgAdminClaim(whoami)) return "Only org and platform admins see bots.";
  return error.serverMessage.includes(PLATFORM_ONLY)
    ? "Bots are listed for org admins once every replica runs this release."
    : error;
}

/** The host command that registers a bot. The narrowing flags are offered once every
 *  replica enforces them: before that, a replica a release behind would ignore them. */
function RegisterCommand({ enforced }: { enforced: boolean }) {
  const flags = enforced ? " [--read-only] [--grants-only viewer] [--acting-for strict]" : "";
  return (
    <p className="text-sm text-text-muted max-w-[72ch]">
      Register a bot on the host with{" "}
      <code className="code-inline text-xs">{`loom bot create --name <name> --org <org> --namespace-role <ns>=<role>${flags}`}</code>
    </p>
  );
}

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString()} ${n === 1 ? one : many}`;
}

/** The bot's use over the answer's window, or why there is none to show. */
function usageLine(bot: AdminBotRow, page: AdminBotsPage): string {
  if (page.use_window_s === undefined) return DASH; // a server a release behind
  if (!bot.use) return page.use_unread ? "use could not be read" : DASH;
  const hours = Math.round(page.use_window_s / 3600);
  return `${plural(bot.use.requests, "request", "requests")} and ${usd(bot.use.cost_usd)} in the last ${hours} hours`;
}

/** The bot's row, and under it the region its Details button opens. The region is always
 *  there, hidden while closed, so the button's `aria-controls` names it; its content, and
 *  the delegations' read, mount on the first open. */
function BotRows({
  bot,
  page,
  platform,
  onChanged,
}: {
  bot: AdminBotRow;
  page: AdminBotsPage;
  platform: boolean;
  onChanged: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [opened, setOpened] = useState(false);
  const [disabling, setDisabling] = useState(false);
  const region = `bot-detail-${bot.org}-${bot.name}`;
  const unknown = bot.flags?.unknown ?? [];

  const disable = async () => {
    const confirmed = await confirmAction({
      title: `Disable bot ${bot.name}?`,
      message: "Its tokens are revoked, its next request is refused, and its key leaves the credential lists.",
      confirmLabel: "Disable",
      danger: true,
    });
    if (!confirmed) return;
    setDisabling(true);
    try {
      const { disabled } = await adminDisableBot({ name: bot.name });
      if (disabled) toast(`Disabled ${bot.name}`, "ok");
      else toast(`${bot.name} was not disabled: no active bot holds the name`, "info");
      onChanged();
    } catch (e) {
      toastError(`Couldn't disable ${bot.name}`, e);
    } finally {
      setDisabling(false);
    }
  };

  return (
    <Fragment>
      <tr className="border-t border-border">
        <td>
          <div className="font-mono text-sm">{bot.name}</div>
          {platform && <div className="text-xs text-text-muted">{bot.org}</div>}
          {bot.public_client === true && (
            <div className="pt-1">
              <Badge text="Public client" state="neutral" size="sm" />
            </div>
          )}
          {bot.answers_unmapped === true && <AnswersUnmapped />}
        </td>
        <td>
          {bot.namespace_roles.length ? (
            <div className="flex flex-wrap gap-1">
              {bot.namespace_roles.map((role) => (
                <Badge key={role} text={role} size="sm" />
              ))}
            </div>
          ) : (
            DASH
          )}
        </td>
        <td className="text-xs">
          {bot.label || unknown.length ? (
            <>
              {bot.label && <div>{bot.label}</div>}
              {unknown.map((flag) => (
                <div key={flag}>unknown flag: {flag}</div>
              ))}
            </>
          ) : (
            DASH
          )}
        </td>
        <td className="text-xs">{usageLine(bot, page)}</td>
        <td className="text-xs">{bot.active ? "active" : "disabled"}</td>
        <td>
          <div className="flex flex-wrap gap-1.5">
            <Button
              type="secondary"
              htmlType="button"
              aria-expanded={open}
              aria-controls={region}
              aria-label={`Details for ${bot.name}`}
              onClick={() => {
                setOpen((v) => !v);
                setOpened(true);
              }}
            >
              Details
            </Button>
            {platform && bot.active && (
              <BusyButton
                type="danger"
                htmlType="button"
                aria-label={`Disable ${bot.name}`}
                busy={disabling}
                onClick={() => void disable()}
              >
                Disable
              </BusyButton>
            )}
          </div>
        </td>
      </tr>
      <tr hidden={!open}>
        <td colSpan={HEADERS.length + 1}>
          <section id={region} aria-label={`Details of ${bot.name}`} hidden={!open}>
            {opened && <BotDetail bot={bot} page={page} platform={platform} onChanged={onChanged} />}
          </section>
        </td>
      </tr>
    </Fragment>
  );
}

/** The label of a bot that answered people it could not match to a Loom account, with
 *  where the docs say how such an answer reads. */
function AnswersUnmapped() {
  return (
    <div className="flex flex-wrap items-center gap-1.5 pt-1">
      <TipTarget tip={UNMAPPED_TIP}>
        <Badge text="Answers unmapped people" state="neutral" size="sm" />
      </TipTarget>
      <ExternalLink href={docsUrl("architecture/security.md", "chat-app-identity")} size="sm">
        How the chat app answers unmapped people
      </ExternalLink>
    </div>
  );
}

function BotDetail({
  bot,
  page,
  platform,
  onChanged,
}: {
  bot: AdminBotRow;
  page: AdminBotsPage;
  platform: boolean;
  onChanged: () => void;
}) {
  const groups = bot.audience_groups;
  return (
    <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-2 py-2 text-sm">
      <dt className="text-text-muted">Acting for</dt>
      <dd>{bot.flags?.acting_for ?? "attribution"}</dd>
      <dt className="text-text-muted">Audience groups</dt>
      <dd>{groups === undefined ? DASH : groups.length ? groups.join(", ") : "none"}</dd>
      <dt className="text-text-muted">Key</dt>
      <dd>{bot.key ? "Key" : bot.issuer ? `Issuer ${bot.issuer}` : "No key"}</dd>
      {bot.public_client === true && bot.client_id_url && (
        <>
          <dt className="text-text-muted">Client ID URL</dt>
          <dd className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs break-all">{bot.client_id_url}</span>
            <CopyButton
              text={bot.client_id_url}
              label="Copy"
              ariaLabel={`Copy the client ID URL of ${bot.name}`}
              className="shrink-0"
            />
          </dd>
        </>
      )}
      <dt className="text-text-muted">Quota</dt>
      <dd>
        {bot.quota ? (
          <BotQuotaCell org={bot.org} name={bot.name} quota={bot.quota} readOnly={!platform} onChanged={onChanged} />
        ) : (
          DASH
        )}
      </dd>
      <dt className="text-text-muted">Reads as</dt>
      <dd>
        <ReadsAs bot={bot} page={page} platform={platform} />
      </dd>
      {platform && bot.active && (
        <>
          <dt className="text-text-muted">Contexts</dt>
          <dd>
            <KeepsContextsApart bot={bot} onChanged={onChanged} />
          </dd>
        </>
      )}
      <dt className="text-text-muted">Delegations</dt>
      <dd>
        <BotDelegations org={bot.org} bot={bot.name} />
      </dd>
      {bot.flags?.delegation === "consented" && (
        <>
          <dt className="text-text-muted">Group consent</dt>
          <dd>
            <BotGroupConsents org={bot.org} bot={bot.name} />
          </dd>
        </>
      )}
    </dl>
  );
}

/** Each identity label the bot declares, with the sources within the reader's view that
 *  map it; a dash from a server a release behind, which lists the labels alone. A platform
 *  admin counts, on request, what each mapping admits (`ReadsAsCounts`); while the count
 *  runs, and when it fails, the list stays. */
function ReadsAs({ bot, page, platform }: { bot: AdminBotRow; page: AdminBotsPage; platform: boolean }) {
  const [counts, setCounts] = useState<BotReadsAsPreview | null>(null);
  const [counting, setCounting] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const mappings = bot.reads_as;
  if (page.use_window_s === undefined || mappings === undefined) return <>{DASH}</>;
  if (mappings.length === 0) return <>none</>;
  if (counts) return <ReadsAsCounts preview={counts} />;
  const count = () => {
    setCounting(true);
    setError(null);
    previewBotReadsAs({ org: bot.org, name: bot.name, labels: mappings.map((m) => m.label) })
      .then(setCounts, setError)
      .finally(() => setCounting(false));
  };
  return (
    <div className="space-y-1">
      <ul className="space-y-1">
        {mappings.map((m) => (
          <li key={m.label}>
            <span className="font-mono text-xs">{m.label}</span>:{" "}
            {m.sources.length ? m.sources.map((s) => `${s.namespace}/${s.name}`).join(", ") : "mapped on no source"}
          </li>
        ))}
      </ul>
      {bot.reads_as_complete === false && <p className="text-xs text-text-muted">more mappings than this page shows</p>}
      {platform && (
        <BusyButton type="secondary" htmlType="button" onClick={count} busy={counting}>
          Count items
        </BusyButton>
      )}
      {error !== null && (
        <p role="alert" className="text-sm text-danger">
          Couldn't count what {bot.name} reads as: {errorLine(error, { read: true })}
        </p>
      )}
    </div>
  );
}

/** Why the dry run counts no copy for a principal, by its `refused`: it admits nothing. */
const REFUSED: Record<NonNullable<BotReadsAsTarget["refused"]>, string> = {
  reads_as_person: "a person: admits nothing",
  unchecked: "couldn't be checked: admits nothing for now",
};

/** A principal with its copies, or why it has none or was not counted. */
function targetCount(t: BotReadsAsTarget): string {
  if (t.refused) return `${t.target} (${REFUSED[t.refused]})`;
  if (t.items === null) return `${t.target} (not counted: past what one dry run reads)`;
  return `${t.target} (${plural(t.items, "item", "items")})`;
}

/** Each label with each source that maps it, and there each principal with how many of the
 *  source's copies hold a list naming it: the dry run `loom bot create --reads-as … --dry-run`
 *  prints. A principal Loom knows as a person, or could not check, admits nothing. */
function ReadsAsCounts({ preview }: { preview: BotReadsAsPreview }) {
  return (
    <div className="space-y-1">
      <ul className="space-y-1">
        {preview.reads_as.map((m) => (
          <li key={m.label}>
            <span className="font-mono text-xs">{m.label}</span>
            {m.sources.length ? (
              <ul className="ml-4 space-y-1">
                {m.sources.map((s) => (
                  <li key={`${s.namespace}/${s.name}`}>
                    {s.namespace}/{s.name}: {s.targets.map(targetCount).join(", ")}
                  </li>
                ))}
              </ul>
            ) : (
              ": mapped on no source"
            )}
          </li>
        ))}
      </ul>
      {!preview.reads_as_complete && <p className="text-xs text-text-muted">more mappings than this page shows</p>}
    </div>
  );
}
