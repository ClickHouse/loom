/**
 * A bot's delegations on Users → Bots: every person's consent for it that the reader's view
 * reaches (`delegation.list`, scope org, which cuts each consent's namespaces to that view),
 * with Revoke. Read when the bot's detail opens; a Person filter and Show more page through
 * them.
 */
import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { listDelegations, revokeDelegation, type DelegationRow } from "../../api/delegation";
import { humanizeError } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { toast, toastError } from "../../components/Toast";
import { confirmAction } from "../../components/ConfirmDialog";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListTime } from "../../components/ui/ListTime";

/** The consents loaded, and the cursor of the page after them ("" on the last). */
interface Listing {
  rows: DelegationRow[];
  cursor: string;
}

export function BotDelegations({ org, bot }: { org: string; bot: string }) {
  // The Person field as typed, and the person the list is filtered by ("" for everyone).
  const [typed, setTyped] = useState("");
  const [person, setPerson] = useState("");
  const [listing, setListing] = useState<Listing | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reads, setReads] = useState(0);
  const [loadingMore, setLoadingMore] = useState(false);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      listDelegations({ org, scope: "org", bot, person }, { signal })
        .then((page) => {
          if (live()) setListing({ rows: page.delegations, cursor: page.next_cursor });
        })
        .catch((e) => {
          if (live()) setError(e);
        });
    },
    [org, bot, person, reads],
  );

  // A filter or a reload in the meantime replaced the listing: the next page is added only
  // to the one its cursor came from.
  const showMore = () => {
    const sent = listing?.cursor;
    if (!sent) return;
    setLoadingMore(true);
    listDelegations({ org, scope: "org", bot, person, cursor: sent })
      .then((page) =>
        setListing((cur) =>
          cur && cur.cursor === sent ? { rows: [...cur.rows, ...page.delegations], cursor: page.next_cursor } : cur,
        ),
      )
      .catch((e) => toastError("Loading more delegations failed", e, { read: true }))
      .finally(() => setLoadingMore(false));
  };

  // A Find for the person already filtered by reads the first page again.
  const find = () => {
    const asked = typed.trim();
    if (asked === person) setReads((n) => n + 1);
    else setPerson(asked);
  };

  const revoke = async (row: DelegationRow) => {
    const confirmed = await confirmAction({
      title: "Revoke this delegation?",
      message: "The bot's next request with it is refused.",
      confirmLabel: "Revoke",
      danger: true,
    });
    if (!confirmed) return;
    try {
      await revokeDelegation({ org, consentId: row.consent_id });
      toast(`Revoked the delegation of ${bot} from ${row.person}`, "ok");
      setReads((n) => n + 1);
    } catch (e) {
      toastError(`Couldn't revoke the delegation of ${bot}`, e);
    }
  };

  return (
    <div className="space-y-2">
      <form
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          find();
        }}
      >
        <TextField
          label="Person"
          value={typed}
          placeholder="Address or login handle"
          onChange={(value) => {
            setTyped(value);
            if (value.trim() === "" && person !== "") setPerson("");
          }}
        />
        <Button type="secondary" htmlType="submit">
          Find
        </Button>
      </form>
      {!!error && (
        <div role="alert" className="flex flex-wrap items-center gap-2 text-sm text-danger">
          <span>Couldn't load the delegations: {humanizeError(error, { read: true })}</span>
          <Button type="secondary" htmlType="button" onClick={() => setReads((n) => n + 1)}>
            Retry
          </Button>
        </div>
      )}
      {!error && listing === null && <p className="text-sm text-text-muted">Loading delegations…</p>}
      {!error && listing !== null && listing.rows.length === 0 && (
        <p className="text-sm text-text-muted">
          {person ? `No delegation of ${bot} for this person` : `No delegation of ${bot}`}
        </p>
      )}
      {!error && listing !== null && listing.rows.length > 0 && (
        <table className="native-table text-sm" aria-label={`Delegations of ${bot}`}>
          <thead>
            <tr>
              <th scope="col">Person</th>
              <th scope="col">Namespaces</th>
              <th scope="col">Audience</th>
              <th scope="col">Granted</th>
              <th scope="col">Expires</th>
              <th scope="col">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {listing.rows.map((row) => (
              <tr key={row.consent_id} className="border-t border-border">
                <td className="font-mono text-xs">{row.person}</td>
                <td className="font-mono text-xs">{row.namespaces.join(", ")}</td>
                <td className="text-xs">{row.audiences.length ? row.audiences.join(", ") : "the person alone"}</td>
                <td className="text-xs">
                  <ListTime time={row.granted_at} quiet />
                </td>
                <td className="text-xs">
                  <ListTime time={row.expires_at} quiet />
                </td>
                <td>
                  <Button
                    type="secondary"
                    htmlType="button"
                    aria-label={`Revoke the delegation of ${bot} from ${row.person}`}
                    onClick={() => void revoke(row)}
                  >
                    Revoke
                  </Button>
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
    </div>
  );
}
