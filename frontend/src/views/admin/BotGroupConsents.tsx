/**
 * A bot's group consents on Users → Bots: the org admin's consents for the bot to read as
 * any member of a group with no approval of theirs (`delegation.admin_consent.list`, each
 * cut to the reader's view), with Add and Revoke. Read when the detail of a bot that reads
 * as people opens. A member opts out on their own page, which this list does not show.
 */
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { listGroupConsents, revokeGroupConsent, setGroupConsent, type GroupConsent } from "../../api/delegation";
import { ApiError, errorRequestId } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import { utcDate } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { toast, toastError } from "../../components/Toast";
import { confirmAction } from "../../components/ConfirmDialog";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListTime } from "../../components/ui/ListTime";

/** The consents loaded, the cursor of the page after them ("" on the last), and the
 *  longest a consent may last from now. */
interface Listing {
  rows: GroupConsent[];
  cursor: string;
  maxDays: number;
}

const DAY = /^\d{4}-\d{2}-\d{2}$/;
const DAY_MS = 86_400_000;

/** A UTC day `days` from today, as "YYYY-MM-DD". */
function dayFromToday(days: number, now = Date.now()): string {
  return new Date(now + days * DAY_MS).toISOString().slice(0, 10);
}

/** What is wrong with the typed day, "" for nothing: a consent ends at the start of a UTC
 *  day after today, at most `maxDays` ahead. */
function dayProblem(day: string, maxDays: number): string {
  const start = new Date(`${day}T00:00:00Z`);
  if (!DAY.test(day) || Number.isNaN(start.getTime()) || start.toISOString().slice(0, 10) !== day) {
    return "Enter a day as YYYY-MM-DD";
  }
  if (day < dayFromToday(1) || day > dayFromToday(maxDays)) {
    return `Pick a day from ${dayFromToday(1)} to ${dayFromToday(maxDays)}`;
  }
  return "";
}

export function BotGroupConsents({ org, bot }: { org: string; bot: string }) {
  const id = useId();
  const [listing, setListing] = useState<Listing | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);
  const [adding, setAdding] = useState(false);
  const [group, setGroup] = useState("");
  const [day, setDay] = useState("");
  const [groupError, setGroupError] = useState("");
  const [dayError, setDayError] = useState("");
  // The server's refusal of the bot itself (one that cannot read as people through a
  // group, or that reads no namespace), which no field of the form can fix.
  const [botError, setBotError] = useState("");
  const [saving, setSaving] = useState(false);
  // The consent whose revoke is in flight: its button ignores a second press, and the
  // other rows' buttons wait for it.
  const [revoking, setRevoking] = useState("");

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      listGroupConsents({ org, bot }, { signal })
        .then((page) => {
          if (live()) setListing({ rows: page.consents, cursor: page.next_cursor, maxDays: page.max_days });
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [org, bot, reads],
  );

  // A reload in the meantime replaced the listing: the next page is added only to the one
  // its cursor came from.
  const showMore = () => {
    const sent = listing?.cursor;
    if (!sent) return;
    setLoadingMore(true);
    listGroupConsents({ org, bot, cursor: sent })
      .then((page) =>
        setListing((cur) =>
          cur && cur.cursor === sent
            ? { ...cur, rows: [...cur.rows, ...page.consents], cursor: page.next_cursor }
            : cur,
        ),
      )
      .catch((e) => toastError("Loading more group consents failed", e, { read: true }))
      .finally(() => setLoadingMore(false));
  };

  const save = async () => {
    if (!listing) return;
    const wanted = group.trim().replace(/^group:/, "");
    const badGroup = wanted ? "" : "Enter the group's id";
    const badDay = dayProblem(day.trim(), listing.maxDays);
    setGroupError(badGroup);
    setDayError(badDay);
    setBotError("");
    if (badGroup || badDay) return;
    setSaving(true);
    try {
      const out = await setGroupConsent({ org, bot, group: wanted, expiresAt: `${day.trim()}T00:00:00Z` });
      toast(`${bot} reads for members of ${wanted} until ${utcDate(out.consent.expires_at)}`, "ok");
      setAdding(false);
      setGroup("");
      setDay("");
      setReads((n) => n + 1);
    } catch (e) {
      const reason = e instanceof ApiError && e.status === 422 ? e.detail.reason : "";
      if (reason === "group_unknown") setGroupError("No group with members has this id");
      else if (reason === "expires_at") setDayError(humanizeError(e));
      else if (reason === "not_delegation_bot" || reason === "no_ceiling") setBotError(humanizeError(e));
      else toastError(`Couldn't add the group consent of ${bot}`, e);
    } finally {
      setSaving(false);
    }
  };

  const revoke = async (row: GroupConsent) => {
    const confirmed = await confirmAction({
      title: `Stop ${bot} reading for ${row.group}?`,
      message: "Its next request for a member of the group is refused.",
      confirmLabel: "Revoke",
      danger: true,
    });
    if (!confirmed) return;
    setRevoking(row.consent_id);
    try {
      const out = await revokeGroupConsent({ org, bot, group: row.group });
      toast(
        `${bot} no longer reads for ${row.group}; its next request is refused within ${out.effective_within_s} seconds`,
        "ok",
      );
      setReads((n) => n + 1);
    } catch (e) {
      toastError(`Couldn't revoke the group consent of ${bot}`, e);
    } finally {
      setRevoking("");
    }
  };

  return (
    <div className="space-y-2">
      {!!error && (
        <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-danger">
          <span>Couldn't load the group consents: {humanizeError(error, { read: true, bare: true })}</span>
          {!!errorRequestId(error) && (
            <span className="text-xs text-text-muted">
              request id <code className="font-mono">{errorRequestId(error)}</code>
            </span>
          )}
          <Button type="secondary" htmlType="button" onClick={() => setReads((n) => n + 1)}>
            Retry
          </Button>
        </div>
      )}
      {!error && listing === null && <p className="text-sm text-text-muted">Loading group consents…</p>}
      {!error && listing !== null && listing.rows.length === 0 && (
        <p className="text-sm text-text-muted">
          No group consent. Members of a group you add here are read for without approving.
        </p>
      )}
      {!error && listing !== null && listing.rows.length > 0 && (
        <table className="native-table text-sm" aria-label={`Group consents of ${bot}`}>
          <thead>
            <tr>
              <th scope="col">Group</th>
              <th scope="col">Namespaces</th>
              <th scope="col">Added by</th>
              <th scope="col">Expires</th>
              <th scope="col">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {listing.rows.map((row) => (
              <tr key={row.consent_id} className="border-t border-border">
                <td className="font-mono text-xs">{row.group}</td>
                <td className="font-mono text-xs">{row.namespaces.join(", ")}</td>
                <td className="text-xs">{row.granted_by}</td>
                <td className="text-xs">
                  <ListTime time={row.expires_at} quiet />
                </td>
                <td>
                  <BusyButton
                    type="secondary"
                    htmlType="button"
                    aria-label={`Revoke the group consent of ${bot} for ${row.group}`}
                    busy={revoking === row.consent_id}
                    disabled={revoking !== "" && revoking !== row.consent_id}
                    onClick={() => void revoke(row)}
                  >
                    Revoke
                  </BusyButton>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {!error && listing?.cursor && (
        <BusyButton type="secondary" htmlType="button" onClick={showMore} busy={loadingMore}>
          Show more
        </BusyButton>
      )}
      {!error && listing !== null && !adding && (
        <Button type="secondary" htmlType="button" onClick={() => setAdding(true)}>
          Add group consent
        </Button>
      )}
      {!error && listing !== null && adding && (
        <form
          className="flex flex-wrap items-start gap-2"
          aria-label={`Add a group consent of ${bot}`}
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <TextField
            label="Group id"
            value={group}
            placeholder="support-team"
            autoComplete="off"
            onChange={(value) => {
              setGroup(value);
              setGroupError("");
            }}
            error={groupError || undefined}
          />
          <div>
            <TextField
              label="Expires (UTC)"
              value={day}
              placeholder="YYYY-MM-DD"
              maxLength={10}
              autoComplete="off"
              aria-describedby={`${id}-day-help`}
              onChange={(value) => {
                setDay(value);
                setDayError("");
              }}
              error={dayError || undefined}
            />
            <p id={`${id}-day-help`} className="m-0 mt-1 text-xs text-text-muted">
              At most {listing.maxDays} days ahead
            </p>
          </div>
          {!!botError && (
            <p role="alert" className="m-0 w-full text-sm text-danger">
              {botError}
            </p>
          )}
          <span className="flex gap-2 pt-6">
            <BusyButton type="primary" htmlType="submit" busy={saving}>
              Save
            </BusyButton>
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => {
                setAdding(false);
                setBotError("");
              }}
            >
              Cancel
            </Button>
          </span>
        </form>
      )}
    </div>
  );
}
