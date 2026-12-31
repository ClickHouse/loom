import { useEffect, useState } from "react";
import { Badge, type BadgeState } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Table } from "@clickhouse/click-ui/Table";
import { TextField } from "@clickhouse/click-ui/TextField";
import { listKnowledgeSources } from "../api/knowledgeSources";
import {
  DELIVERY_LIMIT,
  ERASURE_NOTICE,
  STATE_CHANGED,
  WEBHOOK_EVENTS,
  listWebhookDeliveries,
  listWebhooks,
  registerWebhook,
  removeWebhook,
  webhookSecretPrefix,
  type Webhook,
  type WebhookDelivery,
  type WebhookEvent,
} from "../api/webhooks";
import { statusBadge } from "../lib/knowledgeSources";
import { useIdentity } from "../lib/state";
import { useAbortableEffect } from "../lib/hooks";
import { humanizeError } from "../lib/errorWords";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastError } from "../components/Toast";
import { RowMenu } from "../components/ui/RowMenu";
import { ListState } from "../components/ui/ListState";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, ListTime, Loading, Unavailable } from "../components/ui";

/**
 * The namespace's webhooks: a URL told of every memory write, revision, delete, restore,
 * redaction and erasure, and of a source's move into or out of a failing state, signed
 * with a secret the server reads from an environment variable. The webhook ops are ADMIN:
 * for any other role `unavailable` says why, and the section shows it with Add webhook
 * unavailable and reads nothing. Keyed by its namespace where it is mounted, so a switch
 * starts a fresh section.
 */
export function WebhooksSection({ unavailable = null }: { unavailable?: string | null }) {
  const identity = useIdentity();
  const [hooks, setHooks] = useState<Webhook[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  const [adding, setAdding] = useState(false);
  const [deliveries, setDeliveries] = useState<Webhook | null>(null);
  // A reason that appears while either dialog is open closes it, so nothing is sent below the gate.
  useEffect(() => {
    if (!unavailable) return;
    setAdding(false);
    setDeliveries(null);
  }, [unavailable]);
  const [removing, setRemoving] = useState<ReadonlySet<string>>(new Set());

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      // A role that drops below the gate keeps none of the rows read for the one before.
      if (unavailable) {
        setHooks(null);
        return;
      }
      listWebhooks(identity, { signal })
        .then((r) => live() && setHooks(r.webhooks))
        .catch((e) => live() && setError(e));
    },
    [reload, unavailable],
  );
  const refresh = () => setReload((n) => n + 1);

  const remove = async (h: Webhook) => {
    if (!(await confirmAction({ title: `Stop sending events to ${h.url}?`, confirmLabel: "Remove", danger: true })))
      return;
    setRemoving((ids) => new Set(ids).add(h.webhook_id));
    try {
      const r = await removeWebhook(identity, h.webhook_id);
      toast(r.removed ? "Webhook removed" : "This webhook was already removed", r.removed ? "ok" : "info");
      // Off the list at once, so no second Remove reaches it before the reread answers.
      setHooks((hs) => hs && hs.filter((x) => x.webhook_id !== h.webhook_id));
      refresh();
    } catch (e) {
      toastError("Remove failed", e);
    } finally {
      setRemoving((ids) => {
        const left = new Set(ids);
        left.delete(h.webhook_id);
        return left;
      });
    }
  };

  return (
    <section aria-labelledby="settings-webhooks">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 max-w-2xl">
          <h2 id="settings-webhooks" className="text-text">
            Webhooks
          </h2>
          <p className="text-xs text-text-muted mt-0.5">
            Notify a service when a memory changes or a source here starts or stops failing. Choose which events to
            send, or limit writes and revisions to a tag.
          </p>
        </div>
        <Unavailable reason={unavailable}>
          <Button type="secondary" htmlType="button" iconLeft="plus" onClick={() => setAdding(true)}>
            Add webhook
          </Button>
        </Unavailable>
      </div>
      <div className="mt-3">
        {unavailable && <p className="m-0 text-sm text-text-muted">{unavailable}</p>}
        {!!error && <ListState kind="error" things="webhooks" error={error} onRetry={refresh} />}
        {!unavailable && !error && hooks === null && <Loading label="Loading webhooks" />}
        {!error && hooks?.length === 0 && <p className="text-sm text-text-muted">No webhook yet.</p>}
        {!error && !!hooks?.length && (
          <ul className="divide-y divide-border">
            {hooks.map((h) => (
              <li key={h.webhook_id} className="flex flex-wrap items-center gap-3 py-2">
                <div className="min-w-0 basis-full [overflow-wrap:anywhere] sm:flex-1">
                  <div className="font-mono text-sm">{h.url}</div>
                  <div className="text-xs text-text-muted">
                    {h.require_tag && (
                      <div>
                        Only with tag <code>{h.require_tag}</code>
                      </div>
                    )}
                    {eventsWords(h.events)} · secret <span className="font-mono">{h.secret_ref}</span>
                  </div>
                </div>
                {!h.secret_present && <Badge text="Secret not set" state="warning" size="sm" />}
                <Button
                  type="empty"
                  htmlType="button"
                  aria-label={`Deliveries for ${h.url}`}
                  onClick={() => setDeliveries(h)}
                >
                  Deliveries
                </Button>
                <RowMenu
                  name={h.url}
                  items={[
                    {
                      label: "Remove",
                      danger: true,
                      disabled: removing.has(h.webhook_id),
                      onSelect: () => void remove(h),
                    },
                  ]}
                />
              </li>
            ))}
          </ul>
        )}
      </div>
      {adding && (
        <AddWebhookDialog
          onClose={(added) => {
            setAdding(false);
            if (added) refresh();
          }}
        />
      )}
      {deliveries && <DeliveriesDialog hook={deliveries} onClose={() => setDeliveries(null)} />}
    </section>
  );
}

function AddWebhookDialog({ onClose }: { onClose: (added: boolean) => void }) {
  const identity = useIdentity();
  const [url, setUrl] = useState("");
  const [secretRef, setSecretRef] = useState("");
  const [events, setEvents] = useState<Set<WebhookEvent>>(() => new Set(WEBHOOK_EVENTS));
  const [filtered, setFiltered] = useState(false);
  const [tag, setTag] = useState("");
  const offered = ALL_EVENTS.filter((e) => !filtered || e === "memory.written" || e === "memory.revised");
  const selected = offered.filter((e) => events.has(e));
  const validTag = /^\S{1,128}$/u.test(tag.trim());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const ready = url.trim() !== "" && secretRef.trim() !== "" && selected.length > 0 && (!filtered || validTag) && !busy;

  const toggle = (e: WebhookEvent, on: boolean) =>
    setEvents((cur) => {
      const next = new Set(cur);
      if (on) next.add(e);
      else next.delete(e);
      return next;
    });

  const submit = async () => {
    if (!ready) return;
    setBusy(true);
    setError(null);
    try {
      await registerWebhook(
        identity,
        url.trim(),
        secretRef.trim(),
        filtered ? { types: selected, require_tag: tag.trim() } : selected,
      );
      toast("Webhook added", "ok");
      onClose(true);
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };

  return (
    <Modal open onOpenChange={(v) => !v && onClose(false)} title="Add webhook" className="w-full max-w-[520px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <div className="space-y-4">
          <TextField id="webhook-url" label="URL" value={url} onChange={setUrl} placeholder="https://" />
          <TextField
            id="webhook-secret-ref"
            label="Secret variable"
            value={secretRef}
            onChange={setSecretRef}
            placeholder={`${webhookSecretPrefix(identity.org)}…`}
          />
          <p className="text-xs text-text-muted">
            The name of the server's environment variable that holds the signing secret, never the secret itself:{" "}
            <span className="font-mono [overflow-wrap:anywhere]">{webhookSecretPrefix(identity.org)}</span> and then
            letters and digits.
          </p>
          <Checkbox
            label="Only send events for a specific tag"
            checked={filtered}
            onCheckedChange={(enabled) => setFiltered(enabled === true)}
          />
          {filtered && (
            <div className="space-y-1">
              <TextField
                id="webhook-tag"
                label="Required tag"
                placeholder="share-with-team"
                value={tag}
                onChange={setTag}
              />
              <p className="text-xs text-text-muted">
                A matching write or revision sends the key, version and other metadata. The receiver gets no memory text
                or tags. Removing the tag stops future events. Queued events can still arrive.
              </p>
              {tag && !validTag && (
                <p role="alert" className="text-sm text-error">
                  Enter one tag of up to 128 characters without spaces.
                </p>
              )}
            </div>
          )}
          <fieldset className="space-y-2">
            <legend className="text-sm text-text mb-1">Events</legend>
            {offered.map((e) => (
              <Checkbox key={e} label={e} checked={events.has(e)} onCheckedChange={(c) => toggle(e, c === true)} />
            ))}
            {!filtered && (
              <p className="m-0 text-xs text-text-muted">
                {ERASURE_NOTICE} tells the owner of a table or push source that an erasure removed documents of it.{" "}
                {STATE_CHANGED} tells when a source here starts or stops failing.
              </p>
            )}
          </fieldset>
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={() => onClose(false)}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={!ready} loading={busy}>
            Add webhook
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

// Every event a webhook may take: the memory events, checked by default, then the source
// events.
const ALL_EVENTS: readonly WebhookEvent[] = [...WEBHOOK_EVENTS, ERASURE_NOTICE, STATE_CHANGED];

/** A webhook's events in words: "every event" for all of them, "every memory event" for
 *  the memory events alone. */
function eventsWords(events: WebhookEvent[]): string {
  const memory = WEBHOOK_EVENTS.every((e) => events.includes(e));
  if (memory && events.length === WEBHOOK_EVENTS.length) return "every memory event";
  if (memory && events.length === ALL_EVENTS.length) return "every event";
  return events.join(", ");
}

const DELIVERY_STATE: Record<WebhookDelivery["status"], BadgeState> = {
  pending: "neutral",
  delivered: "success",
  dead: "danger",
};

/** Why a delivery has not arrived: the worker's reason and the receiver's last HTTP
 *  status, either or both; "" once it arrived. */
function deliveryFailure(d: WebhookDelivery): string {
  if (d.status === "delivered") return "";
  return [d.last_error, d.last_status ? `HTTP ${d.last_status}` : ""].filter(Boolean).join(" · ");
}

/** A source state in the words Library → Sources shows it with: "ok" reads "Synced". */
const stateWords = (state = "") => statusBadge(state).text;

/** "source docs: Synced → Sync failed", by the source's name in `names`, else its id. */
function sourceChange(d: WebhookDelivery, names: ReadonlyMap<string, string>): string {
  const id = d.source_id ?? "";
  return `source ${names.get(id) ?? id}: ${stateWords(d.previous_state)} → ${stateWords(d.source_state)}`;
}

/** The webhook's newest events of the last three days and whether each arrived. */
function DeliveriesDialog({ hook, onClose }: { hook: Webhook; onClose: () => void }) {
  const identity = useIdentity();
  const [rows, setRows] = useState<WebhookDelivery[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [retry, setRetry] = useState(0);
  // Each source's name by its id: one list read, made once a source event is listed.
  const [names, setNames] = useState<ReadonlyMap<string, string>>(new Map());
  const sourceListed = !!rows?.some((d) => d.event_type === STATE_CHANGED);
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      listWebhookDeliveries(identity, hook.webhook_id, { signal })
        .then((r) => live() && setRows(r.deliveries))
        .catch((e) => live() && setError(e));
    },
    [hook.webhook_id, retry],
  );
  useAbortableEffect(
    (signal, live) => {
      if (!sourceListed) return;
      // A failed read, or an older server's entries without an id, leaves the ids shown.
      listKnowledgeSources(identity, { signal })
        .then(
          (r) =>
            live() &&
            setNames(new Map(r.sources.flatMap((s) => (s.source_id ? [[s.source_id, s.name] as const] : [])))),
        )
        .catch(() => {});
    },
    [sourceListed],
  );
  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title="Deliveries" className="w-full max-w-[760px]">
      <p className="text-sm text-text-muted mb-3 font-mono truncate">{hook.url}</p>
      {!!error && <ListState kind="error" things="deliveries" error={error} onRetry={() => setRetry((n) => n + 1)} />}
      {!error && rows === null && <Loading label="Loading deliveries" />}
      {!error && rows?.length === 0 && <p className="text-sm text-text-muted">No event in the last three days.</p>}
      {!error && rows !== null && rows.length > 0 && (
        <Table
          aria-label="Webhook deliveries"
          size="sm"
          headers={[
            { label: "Event" },
            { label: "Memory or source" },
            { label: "Status" },
            { label: "When", width: "110px" },
          ]}
          rows={rows.map((d) => {
            const failure = deliveryFailure(d);
            return {
              id: d.event_id,
              items: [
                { label: <span className="font-mono text-xs">{d.event_type}</span> },
                {
                  label:
                    d.event_type === STATE_CHANGED ? (
                      <span className="text-xs">{sourceChange(d, names)}</span>
                    ) : (
                      <span className="font-mono text-xs">{d.memory_key}</span>
                    ),
                },
                {
                  label: (
                    <span className="inline-flex items-center gap-1.5">
                      <Badge text={d.status} state={DELIVERY_STATE[d.status]} size="sm" />
                      {failure && <span className="text-xs text-text-muted">{failure}</span>}
                      {d.attempts > 0 && (
                        <span className="text-xs text-text-muted tabular">
                          {d.attempts} {d.attempts === 1 ? "try" : "tries"}
                        </span>
                      )}
                    </span>
                  ),
                },
                { label: <ListTime time={d.occurred_at} quiet /> },
              ],
            };
          })}
        />
      )}
      {rows?.length === DELIVERY_LIMIT && (
        <p className="mt-2 text-xs text-text-muted">The newest {DELIVERY_LIMIT} events are listed.</p>
      )}
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}
