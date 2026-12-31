import { useCallback, useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import {
  CONNECTION_KINDS,
  disconnectConnection,
  listConnections,
  startConnection,
  type ConnectionEntry,
  type ConnectionKind,
} from "../api/connections";
import { aliasConfirmTicket, listMyAliases, type AliasOrigin, type PersonAlias } from "../api/aliases";
import { listDelegations, revokeDelegation, type DelegationRow } from "../api/delegation";
import { listPresentable, setPresenting, type PresentableSource, type PresenterState } from "../api/presenters";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { Loading, PageHeader } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { SectionHeading } from "../components/ui/SectionHeading";
import { Unavailable } from "../components/ui/Unavailable";
import { PageContainer } from "../layout/PageContainer";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { goToAliasProof } from "../lib/aliasProof";
import { NotAppliedError } from "../lib/notApplied";
import { isOpAbsent } from "../lib/opAbsent";
import { goToConnectionConsent } from "../lib/navigation";
import { urlParam, useStore } from "../lib/state";
import { lacksSignInSession, PROVIDER_LABELS } from "../lib/connections";
import { clearConnectionRefusal, readConnectionRefusal, refusalWords } from "../lib/connectionRefusal";
import { canCallOwnConnections, isOwnPerson } from "../lib/ownConnections";
import { SIGN_IN_SESSION_LINES } from "../lib/errorWords";
import { utcDate, utcTime } from "../lib/format";
import { coveredWords } from "../lib/sourceCovering";
import { dropPresent, keepPresent, takePresent, type PendingPresent } from "../lib/presentAfterConnect";
import { isAuthDisabled } from "../api";

export function ConnectedAccounts() {
  const whoami = useStore((s) => s.whoami);
  const org = useStore((s) => s.identity?.org ?? "");
  const namespace = useStore((s) => s.identity?.namespace ?? "");
  const authed = useStore((s) => s.authed);
  const expired = useStore((s) => s.sessionExpired);
  const setView = useStore((s) => s.setView);
  const person = authed && !expired && isOwnPerson(whoami) && whoami?.org === org;
  const available = person && canCallOwnConnections(whoami);
  // The person's connections as their own list last read them, which Present to decides by
  // too: one read for both sections. Null until read for this person in this org.
  const owner = JSON.stringify([org, whoami?.subject ?? ""]);
  const [connections, setConnections] = useState<{ owner: string; entries: ConnectionEntry[] } | null>(null);
  const onConnections = useCallback((entries: ConnectionEntry[]) => setConnections({ owner, entries }), [owner]);

  return (
    <PageContainer>
      <PageHeader
        title="Connected accounts"
        actions={
          <Button type="secondary" htmlType="button" onClick={() => setView("setup")}>
            Back to settings
          </Button>
        }
      />
      <p className="max-w-2xl text-sm text-text-muted mb-5">
        Connect your own account to use it with document sources. These connections belong to you in this organization.
      </p>
      {available && whoami?.subject ? (
        <>
          {/* A token with no sign-in session is refused the list: none is read. */}
          {lacksSignInSession() ? (
            <p role="status" className="text-sm text-text-muted">
              {SIGN_IN_SESSION_LINES.signIn}
            </p>
          ) : (
            <OwnConnections
              key={JSON.stringify([org, whoami.subject])}
              org={org}
              subject={whoami.subject}
              onConnections={onConnections}
            />
          )}
          {!!namespace && (
            <PresentToSources
              key={JSON.stringify(["present", org, namespace, whoami.subject])}
              org={org}
              namespace={namespace}
              subject={whoami.subject}
              connections={connections?.owner === owner ? connections.entries : null}
            />
          )}
          <BotsThatReadAsYou key={JSON.stringify(["bots", org, whoami.subject])} org={org} subject={whoami.subject} />
        </>
      ) : (
        <p role="status" className="text-sm text-text-muted">
          {isAuthDisabled()
            ? "Sign-in is off on this server. Connected accounts need a sign-in, and a password sign-in is enough: an operator sets LOOM_AUTH_REQUIRED=true, with LOOM_IDENTITY_PROVIDER unset or not single-user."
            : "Sign in with a personal account to manage connected accounts."}
        </p>
      )}
      {person && whoami?.subject && (
        <OwnAliases key={JSON.stringify(["aliases", org, whoami.subject])} org={org} subject={whoami.subject} />
      )}
    </PageContainer>
  );
}

/** The person's connections, Connect, Reconnect and Disconnect. `onConnections` gets each list
 *  read or changed here, and none on a failed first read. */
function OwnConnections({
  org,
  subject,
  onConnections,
}: {
  org: string;
  subject: string;
  onConnections: (entries: ConnectionEntry[]) => void;
}) {
  const mounted = useMounted();
  const actions = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    actions.current = controller;
    return () => controller.abort();
  }, []);
  const current = () => {
    const s = useStore.getState();
    return (
      mounted.current &&
      s.authed &&
      !s.sessionExpired &&
      s.identity?.org === org &&
      s.whoami?.org === org &&
      s.whoami.subject === subject &&
      canCallOwnConnections(s.whoami) &&
      !lacksSignInSession()
    );
  };
  const [connections, setConnections] = useState<ConnectionEntry[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reading, setReading] = useState(true);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState<{ kind: ConnectionKind; disconnect: boolean } | null>(null);
  // A provider's refusal of the consent this page load returned from, shown on its row while
  // this list stays mounted. Its cookie is cleared once the list mounts, so a later visit, a
  // reload or a list mounted for another person reads none.
  const [refusal, setRefusal] = useState(readConnectionRefusal);
  useEffect(clearConnectionRefusal, []);
  // Whether the refused provider read as connected when the list was first read. A later read
  // that finds it connected when it was not means it connected since, and the refusal ends.
  const connectedWhenRefused = useRef<boolean | null>(null);
  const busyRef = useRef(false);
  const navSeq = useStore((s) => s.navSeq);
  const asked = urlParam("kind");
  const selected = CONNECTION_KINDS.find((kind) => kind === asked);
  const providerList = useRef<HTMLUListElement>(null);
  const focusProvider = (kind: ConnectionKind) => {
    providerList.current?.querySelector<HTMLElement>(`#connection-${kind}`)?.focus();
  };
  useEffect(() => {
    if (selected && connections) focusProvider(selected);
  }, [selected, connections !== null, navSeq]);
  // A failed read hands on nothing: Present to offers Present alone, which the server
  // refuses with the step to connect, and keeps a present waiting for the return from a
  // consent until a list reads, since a failed read says nothing about the account.
  useEffect(() => {
    if (connections !== null) onConnections(connections);
  }, [connections, onConnections]);
  useEffect(() => {
    if (!refusal || connections === null) return;
    const connected = connections.some((row) => row.kind === refusal.kind && row.connected);
    if (connectedWhenRefused.current === null) connectedWhenRefused.current = connected;
    else if (connected && !connectedWhenRefused.current) setRefusal(null);
  }, [refusal, connections]);

  useAbortableEffect(
    async (signal, live) => {
      if (!current()) return;
      setReading(true);
      setError(null);
      try {
        const result = await listConnections(org, { signal });
        if (live() && current()) setConnections(result.connections);
      } catch (e) {
        if (live() && current()) setError(e);
      } finally {
        if (live() && current()) setReading(false);
      }
    },
    [org, subject, reload],
  );

  const act = async (entry: ConnectionEntry, disconnect: boolean) => {
    if (busyRef.current || reading || !current() || (!disconnect && entry.connect_available === false)) return;
    busyRef.current = true;
    setBusy({ kind: entry.kind, disconnect });
    try {
      if (disconnect) {
        const confirmed = await confirmAction({
          title: `Disconnect ${PROVIDER_LABELS[entry.kind]}?`,
          message: "This stops your document sources that use this connection and retires their imported copies.",
          confirmLabel: "Disconnect",
          danger: true,
        });
        if (!confirmed || !current()) return;
        const result = await disconnectConnection(org, entry.kind, { signal: actions.current?.signal });
        if (!current()) return;
        if (result.disconnected) {
          focusProvider(entry.kind);
          setConnections(
            (rows) =>
              rows?.map((row) =>
                row.kind === entry.kind
                  ? { ...row, connected: false, stored: false, account_email: null, scopes: [] }
                  : row,
              ) ?? null,
          );
          toast(`${PROVIDER_LABELS[entry.kind]} disconnected`, "ok");
        }
        setReload((n) => n + 1);
      } else {
        // The server replaces a stored connection on reconnect, usable or not, and retires the
        // sources that use it.
        if (entry.connected || entry.stored) {
          const confirmed = await confirmAction({
            title: `Reconnect ${PROVIDER_LABELS[entry.kind]}?`,
            message:
              "Reconnecting replaces this connection, stops the document sources that use it and retires their imported copies. Add them again afterwards.",
            confirmLabel: "Reconnect",
            danger: true,
          });
          if (!confirmed || !current()) return;
        }
        if (refusal?.kind === entry.kind) setRefusal(null);
        const result = await startConnection(entry.kind, { signal: actions.current?.signal });
        if (current()) goToConnectionConsent(result.authorization_url);
      }
    } catch (e) {
      if (current()) toastError(disconnect ? "Disconnect failed" : "Couldn't connect account", e);
    } finally {
      busyRef.current = false;
      if (current()) setBusy(null);
    }
  };

  return (
    <section aria-label="Your connected accounts" aria-busy={connections !== null && reading}>
      <div className="mb-3 flex justify-end">
        <BusyButton
          type="secondary"
          htmlType="button"
          busy={reading}
          disabled={busy !== null}
          onClick={() => setReload((n) => n + 1)}
        >
          Refresh
        </BusyButton>
      </div>
      {!!error && (
        <ListState kind="error" things="connected accounts" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && connections === null && <Loading label="Loading connected accounts" />}
      {!error && connections !== null && (
        <ul ref={providerList} className="divide-y divide-border">
          {CONNECTION_KINDS.map((kind) => {
            const entry = connections.find((row) => row.kind === kind);
            const unavailable =
              entry?.connect_available === false
                ? `An operator must configure ${PROVIDER_LABELS[kind]} connections before you can connect your account.`
                : null;
            // A stored connection the server cannot use now is still the one a connect replaces.
            const kept = !!entry && (entry.connected || !!entry.stored);
            const refused = refusal?.kind === kind ? refusalWords(PROVIDER_LABELS[kind], refusal) : null;
            const refusalId = `connection-${kind}-refusal`;
            const hintId = `connection-${kind}-refusal-hint`;
            return (
              <li key={kind} className="flex flex-wrap items-center gap-3 py-4">
                <div className="min-w-0 flex-1 basis-40">
                  <SectionHeading
                    id={`connection-${kind}`}
                    label={PROVIDER_LABELS[kind]}
                    level={2}
                    focusable
                    describedBy={refused ? (refused.hint ? `${refusalId} ${hintId}` : refusalId) : undefined}
                  />
                  {entry?.connected && entry.account_email && (
                    <p className="m-0 break-all text-sm text-text-muted">{entry.account_email}</p>
                  )}
                  {entry?.connected && !!entry.covered && (
                    <p className="m-0 text-sm text-text-muted">Covered: {coveredWords(entry.covered)}</p>
                  )}
                  <Badge
                    text={
                      entry
                        ? entry.connected
                          ? "Connected"
                          : entry.stored
                            ? "Not usable"
                            : "Not connected"
                        : "Unavailable"
                    }
                    state={entry?.connected ? "success" : "neutral"}
                    size="sm"
                  />
                  {kept && !entry?.connected && (
                    <p className="m-0 mt-1 text-sm text-text-muted">
                      {unavailable
                        ? "This connection is stored but cannot be used now. You can disconnect it."
                        : "This connection is stored but cannot be used now. Reconnect to replace it, or disconnect it."}
                    </p>
                  )}
                  {unavailable && <p className="m-0 mt-1 text-sm text-text-muted">{unavailable}</p>}
                  {refused && (
                    <>
                      {/* Not an alert: focus moves to the heading as the list draws, which cuts an
                          alert off, and a list drawn again after Retry would repeat it. The heading's
                          description reads the line and its hint when it takes focus. */}
                      <p id={refusalId} className="m-0 mt-1 break-words text-sm text-danger">
                        {refused.line}
                      </p>
                      {refused.hint && (
                        <p id={hintId} className="m-0 mt-1 text-sm text-text-muted">
                          {refused.hint}
                        </p>
                      )}
                    </>
                  )}
                </div>
                {entry && (
                  <div className="flex flex-wrap gap-2">
                    <Unavailable reason={unavailable}>
                      <Button
                        type="secondary"
                        htmlType="button"
                        disabled={reading || busy !== null}
                        loading={busy?.kind === kind && !busy.disconnect}
                        aria-label={`${kept ? "Reconnect" : "Connect"} ${PROVIDER_LABELS[kind]}`}
                        onClick={() => void act(entry, false)}
                      >
                        {kept ? "Reconnect" : "Connect"}
                      </Button>
                    </Unavailable>
                    {kept && (
                      <Button
                        type="danger"
                        htmlType="button"
                        disabled={reading || busy !== null}
                        loading={busy?.kind === kind && busy.disconnect}
                        aria-label={`Disconnect ${PROVIDER_LABELS[kind]}`}
                        onClick={() => void act(entry, true)}
                      >
                        Disconnect
                      </Button>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

/** Your listing's progress on an observed source: the first listing while it runs or after
 *  it failed, then when your last complete listing started and how many of its items are
 *  stored or held back. */
function presenterProgress(row: PresentableSource): string {
  if (row.presenter_state !== "presenting") return "";
  if (row.readable_from) {
    const held = row.held_back_count ?? 0;
    const parts = [`Listed ${utcTime(row.readable_from, { day: true })} UTC`, `${row.readable_count ?? 0} stored`];
    if (held > 0)
      parts.push(
        row.single_presenter_offered === false
          ? `${held} held back: no other presenter lists them, and this source stores none of those`
          : `${held} held back: no other presenter lists them, and you did not opt in to storing them`,
      );
    return parts.join(" · ");
  }
  if (row.first_listing_state === "failed")
    return "Your first listing failed; the next one runs on the source's schedule";
  if (row.first_listing_state === "in_progress") return "Listing your account for the first time";
  return "";
}

const PRESENTER_WORDS: Record<PresenterState, string> = {
  presenting: "Presenting",
  waiting: "Presented, waiting to be listed",
  stopped: "Stopped",
  "": "Not presenting",
};

/** The provider of `kind` among those a person connects, else undefined. */
function connectionKind(kind: string): ConnectionKind | undefined {
  return CONNECTION_KINDS.find((known) => known === kind);
}

/** The observed sources on the collections the person reads, and Present or Stop: an observed
 *  source stores one copy of each item, read only by the people whose own account lists it,
 *  so it lists an item for the person only once they present their own connected account to
 *  it. A present confirms the notice the list answered and sends the person's opt-in to
 *  storing the items only they can see; a stop needs no notice. A person whose account of the
 *  source's kind is not connected connects and presents in one flow: the present they
 *  confirmed is sent when the provider's consent brings them back (`presentAfterConnect`). A
 *  person who connected the kind and keeps their own copies of it is told presenting stops
 *  that. `connections` is the person's list of connections (`OwnConnections`), null until
 *  read. The section shows only once the list names a source: a server a release behind
 *  serves none. */
function PresentToSources({
  org,
  namespace,
  subject,
  connections,
}: {
  org: string;
  namespace: string;
  subject: string;
  connections: ConnectionEntry[] | null;
}) {
  const mounted = useMounted();
  const actions = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    actions.current = controller;
    return () => controller.abort();
  }, []);
  const [rows, setRows] = useState<PresentableSource[] | null>(null);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);
  const [optIns, setOptIns] = useState<Record<string, boolean>>({});
  // Taken once, when the list and the connections first answered after the consent brought
  // the person back.
  const returned = useRef<PendingPresent | null | undefined>(undefined);

  useAbortableEffect(
    async (signal, live) => {
      setError(null);
      try {
        const answer = await listPresentable(org, namespace, { signal });
        if (!live()) return;
        setRows(answer.presentable);
        setNotice(answer.notice);
      } catch (e) {
        if (!live()) return;
        // A server a release behind lists no observed source, and registers none.
        if (e instanceof NotAppliedError || isOpAbsent(e)) setRows([]);
        else setError(e);
      }
    },
    [org, namespace, subject, reload],
  );

  const send = async (row: PresentableSource, noticeVersion: number, optIn: boolean) => {
    await setPresenting(org, row.id, true, noticeVersion, {
      signal: actions.current?.signal,
      singlePresenterOptIn: optIn,
    });
    if (!mounted.current) return;
    toast(`You present to ${row.name}`, "ok");
    setReload((n) => n + 1);
  };

  /** The present the person confirmed before the consent, sent once they are back with the
   *  kind connected and the source still listed under the notice they were shown. */
  const resume = async (kept: PendingPresent, listed: PresentableSource[], entries: ConnectionEntry[]) => {
    const row = listed.find((r) => r.id === kept.sourceId);
    if (!row) {
      toast(`${kept.name} is no longer listed here, so you do not present to it`, "error");
      return;
    }
    if (row.presenter_state === "presenting" || row.presenter_state === "waiting") return;
    if (row.notice_version !== kept.noticeVersion) {
      toast(`The notice for ${row.name} changed: read it and present again`, "error");
      return;
    }
    if (!entries.find((entry) => entry.kind === row.kind)?.connected) {
      toast(`Your account is not connected, so you do not present to ${row.name}`, "error");
      return;
    }
    setBusy(row.id);
    try {
      await send(row, kept.noticeVersion, kept.optIn);
    } catch (e) {
      if (!mounted.current) return;
      toastError("Couldn't present", e);
      setReload((n) => n + 1);
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  useEffect(() => {
    if (rows === null || connections === null || returned.current !== undefined) return;
    returned.current = takePresent(org, subject);
    if (returned.current) void resume(returned.current, rows, connections);
  }, [rows, connections]);

  const connectFirst = (row: PresentableSource): ConnectionKind | undefined => {
    const kind = connectionKind(row.kind);
    const entry = connections?.find((c) => c.kind === row.kind);
    return kind && entry && !entry.connected && entry.connect_available !== false ? kind : undefined;
  };

  const act = async (row: PresentableSource, present: boolean) => {
    if (busy !== null) return;
    setBusy(row.id);
    const optIn = optIns[row.id] ?? !!row.single_presenter_opt_in;
    const connect = present ? connectFirst(row) : undefined;
    try {
      const confirmed = await confirmAction(
        connect
          ? {
              title: `Connect ${PROVIDER_LABELS[connect]} and present to ${row.name}?`,
              message: notice,
              confirmLabel: "Connect and present",
            }
          : present
            ? { title: `Present your account to ${row.name}?`, message: notice, confirmLabel: "Present" }
            : {
                title: `Stop presenting to ${row.name}?`,
                message: "Its items stop being read for you now, and its next listing no longer uses your account.",
                confirmLabel: "Stop presenting",
                danger: true,
              },
      );
      if (!confirmed || !mounted.current) return;
      if (connect) {
        keepPresent({ org, subject, sourceId: row.id, name: row.name, noticeVersion: row.notice_version, optIn });
        try {
          const started = await startConnection(connect, { signal: actions.current?.signal });
          if (mounted.current) goToConnectionConsent(started.authorization_url);
        } catch (e) {
          dropPresent();
          if (mounted.current) toastError("Couldn't connect account", e);
        }
        return;
      }
      if (present) {
        await send(row, row.notice_version, optIn);
        return;
      }
      await setPresenting(org, row.id, false, row.notice_version, { signal: actions.current?.signal });
      if (!mounted.current) return;
      toast(`You stopped presenting to ${row.name}`, "ok");
      setReload((n) => n + 1);
    } catch (e) {
      if (!mounted.current) return;
      toastError(present ? "Couldn't present" : "Couldn't stop presenting", e);
      // A changed notice, a lost collection or a removed source: list again.
      setReload((n) => n + 1);
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  if (!error && !rows?.length) return null;
  return (
    <section aria-labelledby="present-to" className="mt-8">
      <SectionHeading id="present-to" label="Present to" level={2} />
      <p className="max-w-2xl text-sm text-text-muted mb-3">
        Observed sources read each item for the people whose own account can open it. Present your connected account to
        one so it reads its items for you.
      </p>
      {!!error && (
        <ListState kind="error" things="observed sources" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && !!rows?.length && (
        <ul className="divide-y divide-border">
          {rows.map((row) => {
            const joined = row.presenter_state === "presenting" || row.presenter_state === "waiting";
            const progress = presenterProgress(row);
            const entry = connections?.find((c) => c.kind === row.kind);
            // The person's own connected sources of the kind keep copies of their items. Only an
            // observed source of their connected account's workspace covers those, which this
            // page does not know, so the hint names that condition.
            const keepsCopy = !joined && !!entry?.connected && typeof entry.covered === "number";
            const connect = joined ? undefined : connectFirst(row);
            const action = joined ? "Stop presenting to" : connect ? "Connect and present to" : "Present to";
            return (
              <li key={row.id} className="flex flex-wrap items-center gap-3 py-3">
                <div className="min-w-0 flex-1 basis-40">
                  <p className="m-0 break-all text-sm font-semibold">{row.name}</p>
                  <p className="m-0 break-all text-sm text-text-muted">
                    {PROVIDER_LABELS[row.kind as ConnectionKind] ?? row.kind} in {row.namespace}
                  </p>
                  <Badge
                    text={PRESENTER_WORDS[row.presenter_state] ?? row.presenter_state}
                    state={row.presenter_state === "presenting" ? "success" : "neutral"}
                    size="sm"
                  />
                  {progress && <p className="m-0 mt-1 text-sm text-text-muted">{progress}</p>}
                  {keepsCopy && (
                    <p className="m-0 mt-1 text-sm text-text-muted">
                      Present to {row.name} to stop keeping your own copy, if it reads the workspace your account is
                      connected to
                    </p>
                  )}
                  {!joined && row.single_presenter_offered !== false && (
                    <div className="mt-2">
                      <Checkbox
                        label={`Store the items of ${row.name} that no other presenter lists`}
                        checked={optIns[row.id] ?? !!row.single_presenter_opt_in}
                        disabled={busy !== null}
                        onCheckedChange={(checked) => setOptIns((held) => ({ ...held, [row.id]: checked === true }))}
                      />
                    </div>
                  )}
                </div>
                <BusyButton
                  type={joined ? "danger" : "secondary"}
                  htmlType="button"
                  busy={busy === row.id}
                  disabled={busy !== null}
                  aria-label={`${action} ${row.name}`}
                  onClick={() => void act(row, !joined)}
                >
                  {joined ? "Stop" : connect ? "Connect and present" : "Present"}
                </BusyButton>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}

/** A listed consent, with whether its page could read the last uses. */
type ShownDelegation = DelegationRow & { lastUseUnread: boolean };

function lastUse(row: ShownDelegation): string {
  if (row.lastUseUnread) return "last use unknown";
  return row.last_used_at ? `last used ${utcDate(row.last_used_at)}` : "not in 30 days";
}

/** Whom the bot reads for the person, in the consent page's words: within the person's own
 *  reach with no audience, else only what one of the named audiences may also read. */
function readsFor(names: string[]): string {
  if (!names.length) return "Reads what you can read, within the bot's own access";
  const who = names.length === 1 ? names[0] : `${names.slice(0, -1).join(", ")} or ${names[names.length - 1]}`;
  return `Reads for you only what ${who} may also read`;
}

/** The rows a page lists, one per consent, with a person's opt-out shown once per bot: it
 *  covers every group consent of the bot, so the first of them stands for the rest. */
function oneOptOutPerBot(rows: DelegationRow[]): DelegationRow[] {
  const opted = new Set<string>();
  return rows.filter((row) => {
    if (row.kind !== "admin_group" || !row.opted_out) return true;
    if (opted.has(row.bot)) return false;
    opted.add(row.bot);
    return true;
  });
}

/** The consents the person gave bots to read as them, and Revoke; and the org admin's group
 *  consents that hold them, and Opt out, which stops the bot reading as them through any
 *  group. A renewal starts from the bot's own link, so nothing here renews. */
function BotsThatReadAsYou({ org, subject }: { org: string; subject: string }) {
  const mounted = useMounted();
  const actions = useRef<AbortController | null>(null);
  useEffect(() => {
    const controller = new AbortController();
    actions.current = controller;
    return () => controller.abort();
  }, []);
  const [rows, setRows] = useState<ShownDelegation[] | null>(null);
  const [cursor, setCursor] = useState("");
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const shown = (page: { delegations: DelegationRow[]; last_use_unread: boolean }) =>
    oneOptOutPerBot(page.delegations).map((row) => ({ ...row, lastUseUnread: page.last_use_unread }));

  useAbortableEffect(
    async (signal, live) => {
      setError(null);
      try {
        const page = await listDelegations({ org, scope: "own" }, { signal });
        if (!live()) return;
        setRows(shown(page));
        setCursor(page.next_cursor);
      } catch (e) {
        if (live()) setError(e);
      }
    },
    [org, subject, reload],
  );

  const showMore = async () => {
    if (!cursor || loadingMore) return;
    setLoadingMore(true);
    try {
      const page = await listDelegations({ org, scope: "own", cursor }, { signal: actions.current?.signal });
      if (!mounted.current) return;
      setRows((current) => [...(current ?? []), ...shown(page)]);
      setCursor(page.next_cursor);
    } catch (e) {
      if (mounted.current) toastError("Couldn't load more bots", e);
    } finally {
      if (mounted.current) setLoadingMore(false);
    }
  };

  const revoke = async (row: ShownDelegation) => {
    if (busy !== null) return;
    setBusy(row.consent_id);
    const group = row.kind === "admin_group";
    try {
      const confirmed = await confirmAction(
        group
          ? {
              title: `Opt out of ${row.bot}?`,
              message:
                "It will stop reading as you through any group. To let it read as you again, approve it when it asks.",
              confirmLabel: "Opt out",
              danger: true,
            }
          : {
              title: `Stop ${row.bot} reading as you?`,
              message: "Its next request with this consent is refused.",
              confirmLabel: "Revoke",
              danger: true,
            },
      );
      if (!confirmed || !mounted.current) return;
      const result = await revokeDelegation({ org, consentId: row.consent_id }, { signal: actions.current?.signal });
      if (!mounted.current) return;
      toast(
        result.opted_out
          ? `${row.bot} no longer reads as you through a group; its next request is refused within ${result.effective_within_s} seconds`
          : result.revoked
            ? `${row.bot} no longer reads as you; its next request is refused within ${result.effective_within_s} seconds`
            : `${row.bot} was already stopped`,
        "ok",
      );
      setReload((n) => n + 1);
    } catch (e) {
      if (mounted.current) toastError("Couldn't revoke", e);
    } finally {
      if (mounted.current) setBusy(null);
    }
  };

  return (
    <section aria-labelledby="bots-reading-as-you" className="mt-8">
      <SectionHeading id="bots-reading-as-you" label="Bots that read as you" level={2} />
      {!!error && <ListState kind="error" things="bots" error={error} onRetry={() => setReload((n) => n + 1)} />}
      {!error && rows === null && <Loading label="Loading bots that read as you" />}
      {!error && rows?.length === 0 && (
        <ListState
          kind="empty"
          icon="user"
          title="No bot reads as you."
          description="A bot asks first, on an authorization page."
        />
      )}
      {!error && !!rows?.length && (
        <>
          <ul className="divide-y divide-border">
            {rows.map((row) =>
              row.kind === "admin_group" ? (
                <GroupConsentRow key={row.consent_id} row={row} busy={busy} onOptOut={() => void revoke(row)} />
              ) : (
                <li key={row.consent_id} className="flex flex-wrap items-center gap-3 py-3">
                  <div className="min-w-0 flex-1 basis-40">
                    <p className="m-0 break-all text-sm font-semibold">{row.bot}</p>
                    <p className="m-0 break-all text-sm text-text-muted">Reads {row.namespaces.join(", ")}</p>
                    <p className="m-0 break-all text-sm text-text-muted">{readsFor(row.audience_names ?? [])}</p>
                    <p className="m-0 text-sm text-text-muted">{lastUse(row)}</p>
                    <Badge
                      text={
                        row.renewable
                          ? `Expires ${utcDate(row.expires_at)}; the bot asks you again before then`
                          : `Expires ${utcDate(row.expires_at)}`
                      }
                      state="neutral"
                      size="sm"
                    />
                  </div>
                  <BusyButton
                    type="danger"
                    htmlType="button"
                    busy={busy === row.consent_id}
                    disabled={busy !== null}
                    aria-label={`Revoke ${row.bot}`}
                    onClick={() => void revoke(row)}
                  >
                    Revoke
                  </BusyButton>
                </li>
              ),
            )}
          </ul>
          {!!cursor && (
            <BusyButton type="secondary" htmlType="button" busy={loadingMore} onClick={() => void showMore()}>
              Show more
            </BusyButton>
          )}
        </>
      )}
    </section>
  );
}

/** An org admin's group consent that holds the person: what the bot reads as them through
 *  the group, and Opt out; once they opted out, that alone. */
function GroupConsentRow({ row, busy, onOptOut }: { row: ShownDelegation; busy: string | null; onOptOut: () => void }) {
  return (
    <li className="flex flex-wrap items-center gap-3 py-3">
      <div className="min-w-0 flex-1 basis-40">
        <p className="m-0 break-all text-sm font-semibold">{row.bot}</p>
        {row.opted_out ? (
          <p className="m-0 break-all text-sm text-text-muted">
            You opted out of {row.bot} reading as you through a group
          </p>
        ) : (
          <>
            <p className="m-0 break-all text-sm text-text-muted">
              {row.bot} reads as you through your group {row.group}, until {utcDate(row.expires_at)}
            </p>
            <p className="m-0 break-all text-sm text-text-muted">Reads {row.namespaces.join(", ")}</p>
          </>
        )}
      </div>
      {!row.opted_out && (
        <BusyButton
          type="danger"
          htmlType="button"
          busy={busy === row.consent_id}
          disabled={busy !== null}
          aria-label={`Opt out of ${row.bot}`}
          onClick={onOptOut}
        >
          Opt out
        </BusyButton>
      )}
    </li>
  );
}

const ORIGIN_LABELS: Record<AliasOrigin, string> = {
  directory: "from your directory",
  admin: "entered by an admin",
};

/** The caller's own email aliases. A pending one admits nothing until the person confirms it
 *  by signing in with it at the identity provider: Confirm asks for a ticket and posts it to
 *  the server's proof page, which leaves for the provider. */
function OwnAliases({ org, subject }: { org: string; subject: string }) {
  const [aliases, setAliases] = useState<PersonAlias[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [busy, setBusy] = useState<string | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      setError(null);
      try {
        const result = await listMyAliases({ signal });
        if (live()) setAliases(result.aliases);
      } catch (e) {
        if (!live()) return;
        // A replica a release behind serves no alias list, and no alias is written until
        // every replica reads them: the person holds none yet.
        if (isOpAbsent(e)) setAliases([]);
        else setError(e);
      }
    },
    [org, subject, reload],
  );

  const confirm = async (alias: PersonAlias) => {
    if (busy !== null) return;
    setBusy(alias.alias_id);
    try {
      const { ticket } = await aliasConfirmTicket(org, alias.alias_id);
      goToAliasProof(ticket);
    } catch (e) {
      toastError("Couldn't start the confirmation", e);
      setBusy(null);
    }
  };

  return (
    <section aria-labelledby="email-aliases" className="mt-8">
      <SectionHeading id="email-aliases" label="Your email aliases" level={2} />
      <p className="max-w-2xl text-sm text-text-muted mb-3">
        Other addresses of yours that an admin or your directory added. Once you confirm one, a document shared with
        that address is shared with you.
      </p>
      {!!error && (
        <ListState kind="error" things="email aliases" error={error} onRetry={() => setReload((n) => n + 1)} />
      )}
      {!error && aliases === null && <Loading label="Loading email aliases" />}
      {!error && aliases?.length === 0 && <p className="text-sm text-text-muted">You have no email aliases.</p>}
      {!error && !!aliases?.length && (
        <ul className="divide-y divide-border">
          {aliases.map((alias) => (
            <li key={alias.alias_id} className="flex flex-wrap items-center gap-3 py-3">
              <div className="min-w-0 flex-1 basis-40">
                <p className="m-0 break-all text-sm">{alias.address}</p>
                <Badge
                  text={alias.state === "verified" ? "Confirmed" : "Waiting for you to confirm"}
                  state={alias.state === "verified" ? "success" : "neutral"}
                  size="sm"
                />
                <p className="m-0 mt-1 text-sm text-text-muted">{ORIGIN_LABELS[alias.origin]}</p>
              </div>
              {alias.state === "pending" && (
                <div className="flex flex-col items-end gap-1">
                  <Button
                    type="secondary"
                    htmlType="button"
                    disabled={busy !== null}
                    loading={busy === alias.alias_id}
                    aria-label={`Confirm ${alias.address}`}
                    onClick={() => void confirm(alias)}
                  >
                    Confirm
                  </Button>
                  <p className="m-0 text-sm text-text-muted">Sign in with this address as its own account</p>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
