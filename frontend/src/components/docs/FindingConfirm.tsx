import { useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { confirmFinding } from "../../api/knowledge";
import { callReason } from "../../lib/callReason";
import { docsText } from "../../lib/docsText";
import { ApiError } from "../../lib/errors";
import { humanizeError } from "../../lib/errorWords";
import type { Finding } from "../../lib/findings";
import { actorName } from "../../lib/grantSubject";
import { useNamespaceRoleRead } from "../../lib/namespaceRole";
import { isOpAbsentNotMissing } from "../../lib/opAbsent";
import { useStore } from "../../lib/state";
import { confirmAction } from "../ConfirmDialog";
import { Unavailable } from "../ui";
import { BusyButton } from "../ui/BusyButton";

export interface FindingConfirmProps {
  /** The org of the document read. */
  org: string;
  finding: Finding;
  /** Reads the links again, with a line to show over them; "" for none. */
  onConfirmed: (notice: string) => void;
  /** The id of the row's name, which describes its Confirm. */
  describedBy?: string;
}

/** The finding's record names another item than the one the row showed. */
const changed = (e: unknown) => e instanceof ApiError && e.status === 409 && e.detail.reason === "finding_changed";

const names = (actors: readonly string[]) => actors.map((a) => actorName(a)).join(", ");

const muted = "text-xs text-text-muted";

/**
 * A finding's chips on its link row, naming the agents that asserted it, and Confirm until a
 * person decides it. Confirm is offered to every reader, unavailable with the role it needs
 * below an admin of the record's namespace, which may not be the document's. The confirm
 * names the item and the record, since no op takes a confirmation back. A server that does
 * not serve the op, or a refusal, is said under the row; a finding whose record names
 * another item since it was read reads the links again under a line that says so.
 */
export function FindingConfirm({ org, finding, onConfirmed, describedBy }: FindingConfirmProps) {
  const read = useNamespaceRoleRead(finding.recordNamespace);
  const whoami = useStore((s) => s.whoami);
  const [busy, setBusy] = useState(false);
  const [line, setLine] = useState("");
  // Set on the press, before the confirm opens: a second press is ignored until it settles.
  const pressed = useRef(false);
  const reason = callReason("knowledge.links.confirm", read, whoami, finding.recordNamespace);

  const confirm = async () => {
    if (reason || pressed.current) return;
    pressed.current = true;
    setLine("");
    try {
      const ok = await confirmAction({
        title: docsText("ui.item_links.finding.confirm_title"),
        message: docsText("ui.item_links.finding.confirm_message", {
          item: finding.itemLabel,
          record: finding.recordLabel,
        }),
        confirmLabel: docsText("ui.item_links.finding.confirm"),
      });
      if (!ok) return;
      setBusy(true);
      await confirmFinding(org, finding);
      onConfirmed("");
    } catch (e) {
      if (changed(e)) onConfirmed(docsText("ui.item_links.finding.changed"));
      else setLine(isOpAbsentNotMissing(e) ? docsText("ui.item_links.finding.not_served") : humanizeError(e));
    } finally {
      pressed.current = false;
      setBusy(false);
    }
  };

  return (
    <>
      <div className="flex flex-wrap items-center gap-2">
        <Badge text={docsText("ui.item_links.finding.chip")} state="info" size="sm" />
        <span className={muted}>{docsText("ui.item_links.finding.by", { agents: names(finding.agents) })}</span>
        {finding.decided ? (
          <>
            <Badge text={docsText("ui.item_links.finding.decided")} state="success" size="sm" />
            {finding.confirmers.length > 0 && (
              <span className={muted}>
                {docsText("ui.item_links.finding.confirmed_by", { people: names(finding.confirmers) })}
              </span>
            )}
          </>
        ) : (
          <Unavailable reason={reason}>
            <BusyButton
              type="secondary"
              htmlType="button"
              busy={busy}
              aria-describedby={describedBy}
              onClick={() => void confirm()}
            >
              {docsText("ui.item_links.finding.confirm")}
            </BusyButton>
          </Unavailable>
        )}
      </div>
      {line && (
        <p role="alert" className="m-0 text-xs text-danger">
          {line}
        </p>
      )}
    </>
  );
}
