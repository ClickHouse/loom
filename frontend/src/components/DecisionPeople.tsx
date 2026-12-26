import { Badge } from "@clickhouse/click-ui/Badge";
import type { DecisionBasis, DecisionPeople as People } from "../api";
import { BASIS_WORDS } from "../lib/decisionWords";
import { utcDate } from "../lib/format";
import { TipTarget } from "./ui";

// Who decided, who carries the decision out and when it is due, each with how it is known.

export const PEOPLE_UNREAD_LINE = "Couldn't read who decided, who owns this decision and when it's due.";

/** Whether the read could not load the decision's people fields. */
export function peopleUnread(degraded: readonly string[] | undefined): boolean {
  return (degraded ?? []).some((d) => d.startsWith("decision_trust: people_unread"));
}

// Each role's definition, read on hover or focus of its name.
const ROLE_TIPS = {
  decision_maker: "Decision maker: who the sources say decided",
  owner: "Owner: who the sources say carries it out",
} as const;

interface Field {
  label: string;
  tip?: string;
  value: string;
  basis: DecisionBasis | undefined;
  /** A person named only from a source's own field or with no support: a person has yet to
   *  confirm who it is. */
  lead?: boolean;
}

const isLead = (basis: DecisionBasis | undefined) => basis === "field" || basis === "asserted";

/** A person's name as the record holds it, quoted: the wire serves no address to link to. */
const quoted = (name: string) => `“${name}”`;

/** The fields the record holds, in reading order; a field the record does not hold is left
 *  out. */
function fields(people: People): Field[] {
  const out: Field[] = [];
  if (people.decision_maker)
    out.push({
      label: "Decision maker",
      tip: ROLE_TIPS.decision_maker,
      value: quoted(people.decision_maker),
      basis: people.decision_maker_basis,
      lead: isLead(people.decision_maker_basis),
    });
  if (people.owner)
    out.push({
      label: "Owner",
      tip: ROLE_TIPS.owner,
      value: quoted(people.owner),
      basis: people.owner_basis,
      lead: isLead(people.owner_basis),
    });
  if (people.due) out.push({ label: "Due", value: utcDate(people.due) || people.due, basis: people.due_basis });
  return out;
}

/** The decision's people fields, each with its basis as a badge's text; the unread line in
 *  their place when the read could not load them; nothing when the record holds none.
 *  `leads` (a people lead's row in the Review queue) says beside an owner or decision maker
 *  no person confirmed that it is not confirmed. */
export function DecisionPeople({
  people,
  degraded,
  leads = false,
}: {
  people: People;
  degraded?: readonly string[];
  leads?: boolean;
}) {
  if (peopleUnread(degraded)) return <p className="mt-3 text-xs text-text-muted">{PEOPLE_UNREAD_LINE}</p>;
  const shown = fields(people);
  if (!shown.length) return null;
  return (
    <dl className="mt-3 grid grid-cols-[max-content_1fr] items-center gap-x-3 gap-y-1 text-xs">
      {shown.map((f) => (
        <div key={f.label} className="contents">
          <dt className="text-text-muted">
            {f.tip ? (
              <TipTarget tip={f.tip} underline>
                {f.label}
              </TipTarget>
            ) : (
              f.label
            )}
          </dt>
          <dd className="flex flex-wrap items-center gap-2">
            <span>{f.value}</span>
            {f.basis && <Badge size="sm" state="neutral" text={BASIS_WORDS[f.basis]} />}
            {leads && f.lead && <span className="font-medium">{`${f.label} not confirmed`}</span>}
          </dd>
        </div>
      ))}
    </dl>
  );
}
