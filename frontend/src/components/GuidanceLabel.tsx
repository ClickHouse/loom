import { memo, useId, useState, type MouseEvent } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import type { DefinitionDisputeDetail, SearchHit } from "../api";
import { isModifiedClick } from "../lib/graphLink";
import { navigationHref, useStore } from "../lib/state";
import { NameBadge } from "./AgentBadge";

type Guidance = SearchHit["use_guidance"];

/** The team and product a definition declares it applies to, as one line; a key this build
 *  does not know is not shown, and a definition that declares neither reads "not declared".
 *  Beside the chip: the one module every view of a definition's dispute loads. */
export const appliesTo = (scope: { team?: string; product?: string } | undefined) =>
  [scope?.team && `team ${scope.team}`, scope?.product && `product ${scope.product}`].filter(Boolean).join(" · ") ||
  "not declared";

/** What a dispute's state says of a definition, and the line that closes the list of the
 *  other definitions. The words for definitions that both stand never say "disputed". */
const STATES = {
  suspected: {
    badge: <Badge text="Disputed" state="warning" size="sm" />,
    closing: "None is preferred: show both, or ask which applies.",
  },
  confirmed: {
    badge: <Badge text="Disagreement confirmed" state="warning" size="sm" />,
    closing: "None is preferred: show both, or ask which applies.",
  },
  alternatives: {
    badge: <Badge text="Alternatives" state="neutral" size="sm" />,
    closing: "These apply to different teams, products or periods.",
  },
  allowed: {
    badge: <Badge text="Both apply" state="success" size="sm" />,
    closing: "An admin recorded that both apply.",
  },
};

/** The state a hit's guidance shows, or null for none: the dispute was not read (`unknown`),
 *  the hit carries no object, or no other definition shares its name. A state this build
 *  does not know reads as disputed only while the dispute is unresolved. */
function shownState(guidance: Guidance): keyof typeof STATES | null {
  const detail = guidance?.definition_dispute;
  if (!guidance || !detail || guidance.dispute === "unknown") return null;
  if (detail.others.length === 0 && !detail.incomplete) return null;
  if (detail.state in STATES) return detail.state as keyof typeof STATES;
  return guidance.dispute === "unresolved" ? "suspected" : null;
}

/** Whether a definition's name is disputed, as a badge and no control: a row shows it
 *  without the label. A memo: Click UI's Badge measures its text on every render. */
export const DisputeChip = memo(function DisputeChip({ hit }: { hit: SearchHit }) {
  const state = shownState(hit.use_guidance);
  return state && <span className="inline-flex align-middle">{STATES[state].badge}</span>;
});

/** A dispute's state as its badge, in the chip's words. A state this build does not hold,
 *  and none (a server that tells none apart), read as disputed. */
export const DisputeStateBadge = memo(function DisputeStateBadge({ state }: { state: string | undefined }) {
  return STATES[state !== undefined && state in STATES ? (state as keyof typeof STATES) : "suspected"].badge;
});

/** The link to the Review queue's Definitions tab, filtered to one name: a plain click
 *  opens it here, a modified one (a new tab or window) is the browser's. */
export function DefinitionsTabLink({ term }: { term: string }) {
  const navigate = useStore((s) => s.navigate);
  const query = { tab: "definitions", term };
  return (
    <Link
      href={navigationHref("admin:review_queue", query)}
      size="sm"
      onClick={(e: MouseEvent) => {
        if (isModifiedClick(e)) return;
        e.preventDefault();
        navigate("admin:review_queue", { query });
      }}
    >
      Open in the Review queue
    </Link>
  );
}

/** The other definitions of a served definition's name, behind a toggle that starts
 *  closed: each as data with its own writer, in the order served, none marked as right. */
function OtherDefinitions({ detail, closing }: { detail: DefinitionDisputeDetail; closing: string }) {
  const [open, setOpen] = useState(false);
  const panel = useId();
  return (
    <div>
      <Button type="empty" htmlType="button" aria-expanded={open} aria-controls={panel} onClick={() => setOpen(!open)}>
        Other definitions ({detail.others.length})
        <Icon name={open ? "chevron-down" : "chevron-right"} size="sm" aria-hidden="true" />
      </Button>
      <div id={panel} hidden={!open} className="mt-1 flex flex-col gap-2">
        <p>This definition applies to: {appliesTo(detail.applies_to)}</p>
        <ul className="flex flex-col gap-2">
          {detail.others.map((other) => (
            <li key={other.memory_key} className="flex flex-col gap-1">
              <span className="flex flex-wrap items-center gap-2">
                <span className="font-mono wrap-anywhere">{other.memory_key}</span>
                {other.actor && <NameBadge name={other.actor} />}
              </span>
              <span>Applies to: {appliesTo(other.applies_to)}</span>
              {other.body === null ? (
                <span>Its text is not shown.</span>
              ) : (
                <span className="whitespace-pre-wrap wrap-anywhere text-text">{other.body}</span>
              )}
            </li>
          ))}
        </ul>
        <p>{closing}</p>
        {detail.incomplete && <p>This list may not be complete: a definition or part of its text is left out.</p>}
        <DefinitionsTabLink term={detail.names[0] ?? ""} />
      </div>
    </div>
  );
}

/** How the server suggests a hit is used. A disputed definition also shows its state; with
 *  `reasons` it lists the other definitions of the name, and without (inside an option
 *  button) the state alone, since no control sits inside a control. */
export function GuidanceLabel({ hit, reasons = false }: { hit: SearchHit; reasons?: boolean }) {
  const guidance = hit.use_guidance;
  if (!guidance) return null;
  const state = shownState(guidance);
  const detail = guidance.definition_dispute;
  const use = (
    <>
      Suggested use: {guidance.next_step.replaceAll("_", " ")} <DisputeChip hit={hit} />
    </>
  );
  if (!reasons) return <span className="block text-xs text-text-muted">{use}</span>;
  return (
    <div className="text-xs text-text-muted">
      <span className="block">{use}</span>
      {guidance.reasons.length > 0 && (
        <span className="block">{guidance.reasons.map((reason) => reason.replaceAll("_", " ")).join(", ")}</span>
      )}
      {state && detail && <OtherDefinitions detail={detail} closing={STATES[state].closing} />}
    </div>
  );
}
