/**
 * A bot's own quota on the Users page (docs/architecture/failure-and-recovery.md, "Rate
 * limits"): its rate, burst, daily requests and daily cost bound as set, read from the
 * registered bots, and for a platform admin the dialog that sets them and the control that
 * clears them. An unset rate leaves the bot the subject tier's share ("shared rate"); an
 * unset daily bound is "no daily cap".
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { clearBotQuota, listBots, setBotQuota, type BotQuota, type BotQuotaBounds } from "../../api";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { usd } from "../../lib/usd";
import { toast, toastError } from "../../components/Toast";
import { confirmAction } from "../../components/ConfirmDialog";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { fieldError } from "../../components/ui/fieldError";
import { Alert } from "../../components/ui";

// The bounds the server takes (`server/core/bot_quota.py`).
const MAX_RATE = 10_000;
const MAX_BURST = 100_000;
const MAX_DAILY_REQUESTS = 1_000_000_000;
const MAX_DAILY_COST = 1_000_000;

/** Each registered bot's quota by name, in the org read; "hidden" when there is none to show:
 *  the server withholds the bots (403, or 404 from an older build), its answer carries no
 *  quota (an older build's), or the org has no registered bot; null until the first answer. */
export type BotQuotas = Map<string, BotQuota> | "hidden" | null;

/** The bot a Users row is, for a bot's own subject `sa:<name>`; null for any other row (a
 *  person, or an agent `sa:<trust>:<agent>`). */
export function botOfSubject(subject: string): string | null {
  if (!subject.startsWith("sa:")) return null;
  const name = subject.slice(3);
  return name && !name.includes(":") ? name : null;
}

/** The quotas of `org`'s registered bots while `enabled`; `reload` reads them again. */
export function useBotQuotas(org: string | undefined, enabled: boolean): { quotas: BotQuotas; reload: () => void } {
  const [quotas, setQuotas] = useState<BotQuotas>(null);
  const [reads, setReads] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      if (!org || !enabled) return;
      listBots(signal)
        .then((answer) => {
          if (!live()) return;
          const own = answer.bots.filter((b) => b.org === org && b.quota !== undefined);
          setQuotas(own.length ? new Map(own.map((b) => [b.name, b.quota as BotQuota])) : "hidden");
        })
        .catch((e) => {
          if (!live()) return;
          if (e instanceof ApiError && (e.status === 403 || e.status === 404)) setQuotas("hidden");
          else toastError("Reading the bot quotas failed", e, { read: true });
        });
    },
    [org, enabled, reads],
  );
  return { quotas, reload: () => setReads((n) => n + 1) };
}

function figure(n: number): string {
  return n.toLocaleString(undefined, { maximumFractionDigits: 2 });
}

/** The burst a rate gets when none is sent: one second's calls, at least one. */
function defaultBurst(rate: number): number {
  return Math.max(1, rate);
}

/** The quota's lines as the cell shows them. */
export function quotaLines(q: BotQuota): string[] {
  const rate =
    q.rate_per_s === null
      ? "shared rate"
      : `${figure(q.rate_per_s)} calls a second, burst ${figure(q.burst ?? defaultBurst(q.rate_per_s))}`;
  const requests = q.daily_requests > 0 ? `${figure(q.daily_requests)} requests a day` : "no daily cap on requests";
  const cost = q.daily_cost_usd > 0 ? `${usd(q.daily_cost_usd)} a day` : "no daily cap on spend";
  return [rate, requests, cost];
}

/** A bot's quota as set, with Set… and Clear for a platform admin (`canEdit`). */
export function BotQuotaCell({
  org,
  name,
  quota,
  canEdit,
  onChanged,
}: {
  org: string;
  name: string;
  quota: BotQuota;
  canEdit: boolean;
  onChanged: () => void;
}) {
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const clear = async () => {
    const confirmed = await confirmAction({
      title: `Clear the quota of ${name}?`,
      message: "The bot keeps the org's and its credential's rate limits, and no daily cap holds it.",
      confirmLabel: "Clear",
      danger: true,
    });
    if (!confirmed) return;
    setBusy(true);
    try {
      await clearBotQuota(org, name);
      toast(`Cleared the quota of ${name}`, "ok");
      onChanged();
    } catch (e) {
      toastError(`Couldn't clear the quota of ${name}`, e);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="text-xs">
      <ul className="space-y-0.5 text-text-muted">
        {quotaLines(quota).map((line) => (
          <li key={line}>{line}</li>
        ))}
      </ul>
      {canEdit && (
        <div className="mt-1 flex gap-1.5">
          <Button
            type="secondary"
            htmlType="button"
            aria-label={`Set… the quota of ${name}`}
            disabled={busy}
            onClick={() => setEditing(true)}
          >
            Set…
          </Button>
          {quota.own && (
            <Button
              type="secondary"
              htmlType="button"
              aria-label={`Clear the quota of ${name}`}
              disabled={busy}
              onClick={() => void clear()}
            >
              Clear
            </Button>
          )}
        </div>
      )}
      {editing && (
        <BotQuotaDialog
          org={org}
          name={name}
          quota={quota}
          onClose={() => setEditing(false)}
          onSaved={() => {
            setEditing(false);
            toast(`Set the quota of ${name}`, "ok");
            onChanged();
          }}
        />
      )}
    </div>
  );
}

/** A field's entry: blank, or a number within [low, high] (`whole`: an integer). */
function entry(value: string, low: number, high: number, whole = false): number | null | "bad" {
  if (value.trim() === "") return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n < low || n > high || (whole && !Number.isInteger(n))) return "bad";
  return n;
}

/** Set a bot's quota: every field blank but one is allowed, and the quota sent replaces the
 *  one set. */
export function BotQuotaDialog({
  org,
  name,
  quota,
  onClose,
  onSaved,
}: {
  org: string;
  name: string;
  quota: BotQuota;
  onClose: () => void;
  onSaved: () => void;
}) {
  const shown = (n: number | null) => (n === null || n === 0 ? "" : String(n));
  const [rate, setRate] = useState(shown(quota.rate_per_s));
  // A burst at its rate's default stays blank, so a changed rate takes its own default.
  const [burst, setBurst] = useState(
    quota.rate_per_s !== null && quota.burst !== defaultBurst(quota.rate_per_s) ? shown(quota.burst) : "",
  );
  const [requests, setRequests] = useState(shown(quota.daily_requests));
  const [cost, setCost] = useState(shown(quota.daily_cost_usd));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const r = entry(rate, Number.MIN_VALUE, MAX_RATE);
  const b = entry(burst, 1, MAX_BURST);
  const d = entry(requests, 0, MAX_DAILY_REQUESTS, true);
  const c = entry(cost, 0, MAX_DAILY_COST);
  const rateError = r === "bad" ? `Enter a rate above 0, at most ${MAX_RATE.toLocaleString()}.` : null;
  const burstError =
    b === "bad"
      ? `Enter a burst from 1 to ${MAX_BURST.toLocaleString()}.`
      : b !== null && r === null
        ? "A burst needs a rate."
        : null;
  const requestsError = d === "bad" ? `Enter a whole number up to ${MAX_DAILY_REQUESTS.toLocaleString()}.` : null;
  const costError = c === "bad" ? `Enter an amount up to ${MAX_DAILY_COST.toLocaleString()}.` : null;
  const bounds: BotQuotaBounds = {};
  if (typeof r === "number") bounds.rate_per_s = r;
  if (typeof b === "number") bounds.burst = b;
  if (typeof d === "number" && d > 0) bounds.daily_requests = d;
  if (typeof c === "number" && c > 0) bounds.daily_cost_usd = c;
  const fieldsValid = !rateError && !burstError && !requestsError && !costError;
  const bounding =
    bounds.rate_per_s !== undefined || bounds.daily_requests !== undefined || bounds.daily_cost_usd !== undefined;
  const valid = fieldsValid && bounding;

  const save = async () => {
    setBusy(true);
    setError(null);
    try {
      await setBotQuota(org, name, bounds);
      onSaved();
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Quota of ${name}`}
      className="w-full max-w-[520px]"
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (valid) void save();
        }}
      >
        <div className="space-y-4">
          <p className="text-sm text-text-muted leading-relaxed">
            Every call this bot is behind draws its quota, beside the org's and its credential's rate limits. A blank
            rate leaves it the shared rate, and a blank daily field sets no daily cap. Daily counts run over the last 24
            hours. Daily spend counts the spend records that name this bot.
          </p>
          <NumberField
            id="bot-quota-rate"
            label="Rate (calls a second)"
            min={0}
            step="any"
            value={rate}
            onChange={(v) => setRate(String(v))}
            {...fieldError("bot-quota-rate-error", rateError)}
          />
          <NumberField
            id="bot-quota-burst"
            label="Burst (calls at once; blank: one second's calls)"
            min={1}
            step={1}
            value={burst}
            onChange={(v) => setBurst(String(v))}
            {...fieldError("bot-quota-burst-error", burstError)}
          />
          <NumberField
            id="bot-quota-requests"
            label="Daily requests"
            min={0}
            step={1}
            value={requests}
            onChange={(v) => setRequests(String(v))}
            {...fieldError("bot-quota-requests-error", requestsError)}
          />
          <NumberField
            id="bot-quota-cost"
            label="Daily spend (USD)"
            min={0}
            step="any"
            value={cost}
            onChange={(v) => setCost(String(v))}
            {...fieldError("bot-quota-cost-error", costError)}
          />
          {fieldsValid && !bounding && (
            <p className="text-sm text-text-muted">Set a rate, daily requests or a daily spend.</p>
          )}
          {error && <Alert role="alert" state="danger" text={error} />}
        </div>
        <ModalFooter>
          <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || !valid} loading={busy}>
            Save
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}
