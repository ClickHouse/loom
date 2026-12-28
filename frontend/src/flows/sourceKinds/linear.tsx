/**
 * A tracker source's fields: its teams or projects and the data sets each team reads, on
 * the add form and in Edit items, and its lifecycle options: who reads its private teams'
 * issues, chosen on the add form and shown read-only in Edit items, since the server fixes
 * it at add; and whether an archived issue is kept or retired, on both. "Members of each
 * private team" is offered only where `knowledge.source.list` answers
 * `linear_private_team_members`; every reader of the namespace needs the person's
 * attestation, sent as `private_teams_attested`.
 */
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Link } from "@clickhouse/click-ui/Link";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { ChoiceGroup } from "../../components/ui/ChoiceGroup";
import {
  ARCHIVED_OPTIONS,
  ARCHIVED_WORDS,
  LINEAR_DATA_SETS,
  linearTeams,
  PRIVATE_TEAMS_ATTESTATION,
  PRIVATE_TEAMS_WORDS as WORDS,
  privateTeamsWords,
  toggleLinearInclude,
  type ArchivedChoice,
  type PrivateAccess,
  type SetField,
  type SourceForm,
} from "../../lib/knowledgeSources";
import type { KindFieldsProps } from "./index";

/** The data sets a tracker team or workspace reads, as checkboxes: customer requests only
 *  on a restricted namespace (`restricted`), on the add form and in Edit items. */
export function DataSetChecks({
  chosen,
  restricted,
  onChange,
}: {
  chosen: readonly string[];
  restricted: boolean;
  onChange: (next: string[]) => void;
}) {
  return (
    <>
      {LINEAR_DATA_SETS.filter((o) => restricted || o.value !== "customer_requests").map((o) => (
        <Checkbox
          key={o.value}
          label={o.label}
          checked={chosen.includes(o.value)}
          onCheckedChange={() => onChange(toggleLinearInclude(chosen, o.value))}
        />
      ))}
    </>
  );
}

/** The link that opens a second Add a source for customer requests. */
export const ROUTE_CUSTOMER_REQUESTS = "Route customer requests to another source…";

/** A new tracker source's teams (unless it reads the whole workspace) and the data sets
 *  each reads; or, read by project, its projects. Where the place is not restricted, its
 *  customer requests can go to a second source on a restricted place. */
export function LinearItemsFields({ form, set, noun, restricted, onRouteCustomerRequests }: KindFieldsProps) {
  if (!linearTeams(form))
    return (
      <TextAreaField
        id="ksrc-projects"
        label="Projects (project ids, UUIDs, one per line)"
        rows={3}
        className="font-mono"
        value={form.projects}
        onChange={(v) => set("projects", v)}
      />
    );
  return (
    <>
      {form.linearScope === "teams" && (
        <TextAreaField
          id="ksrc-teams"
          label="Teams (keys such as ENG, or team ids, one per line)"
          rows={3}
          className="font-mono"
          value={form.teams}
          onChange={(v) => set("teams", v)}
        />
      )}
      <fieldset>
        <legend className="mb-1.5 block text-xs font-medium text-text-muted">Data sets to read</legend>
        <div className="flex flex-wrap gap-4">
          <DataSetChecks
            chosen={form.linearInclude}
            restricted={restricted}
            onChange={(next) => set("linearInclude", next)}
          />
        </div>
        {!restricted && (
          <p className="mt-1 flex flex-wrap items-center gap-x-2 text-xs text-text-muted">
            <span>Customer requests are offered on a restricted {noun} only.</span>
            {onRouteCustomerRequests && (
              <Link component="button" type="button" size="sm" onClick={onRouteCustomerRequests}>
                {ROUTE_CUSTOMER_REQUESTS}
              </Link>
            )}
          </p>
        )}
      </fieldset>
    </>
  );
}

/** Who reads a new tracker source's private teams, members of each one where the
 *  deployment offers it (`teamMembers`), and whether an archived issue is kept; a source
 *  read by project takes neither. */
export function LinearOptionsFields({ form, set, teamMembers }: KindFieldsProps) {
  if (!linearTeams(form)) return null;
  return (
    <>
      <LinearPrivateTeams form={form} set={set} members={teamMembers} />
      <LinearArchived value={form.archived} onChange={(v) => set("archived", v)} />
    </>
  );
}

/** The attestation's checkbox, which the add dialog focuses after Add cleared it. */
export const PRIVATE_TEAMS_ATTESTED_ID = "linear-private-teams-attested";

/** The Private teams choice of a tracker add, with the attestation under namespace access.
 *  `members`: the deployment offers member access to this caller. */
export function LinearPrivateTeams({ form, set, members }: { form: SourceForm; set: SetField; members: boolean }) {
  // A radio takes no empty value: leaving private teams out is "none" here, "" in the form.
  const options = [
    { value: "none" as const, label: WORDS.leaveOut, hint: WORDS.leaveOutHint },
    ...(members ? [{ value: "members" as const, label: WORDS.members, hint: WORDS.membersHint }] : []),
    { value: "namespace" as const, label: WORDS.namespace, hint: WORDS.namespaceHint },
  ];
  return (
    <div className="space-y-2">
      <ChoiceGroup<"none" | PrivateAccess>
        label={WORDS.legend}
        value={form.privateTeams || "none"}
        onChange={(v) => {
          // The statement is given for namespace access as it is chosen, never carried over.
          set("privateTeams", v === "none" ? "" : v);
          set("privateTeamsAttested", false);
        }}
        options={options}
        description={WORDS.fixed}
      />
      {form.privateTeams === "namespace" && (
        <Checkbox
          id={PRIVATE_TEAMS_ATTESTED_ID}
          label={PRIVATE_TEAMS_ATTESTATION}
          checked={form.privateTeamsAttested}
          onCheckedChange={(v) => set("privateTeamsAttested", v === true)}
        />
      )}
    </div>
  );
}

/** The Archived issues choice: keep an archived issue, marked archived, or retire it. */
export function LinearArchived({
  value,
  onChange,
}: {
  value: ArchivedChoice;
  onChange: (value: ArchivedChoice) => void;
}) {
  return (
    <ChoiceGroup<ArchivedChoice>
      label={ARCHIVED_WORDS.label}
      value={value}
      onChange={onChange}
      options={ARCHIVED_OPTIONS}
    />
  );
}

/** Who reads a stored tracker source's private teams, which no update changes, with how to
 *  change it, or, for every reader of the namespace, how to withdraw the attestation. */
export function LinearPrivateTeamsFixed({ access }: { access: PrivateAccess | "" }) {
  return (
    <div className="space-y-1">
      <p className="text-sm">
        <span className="font-medium">{WORDS.legend}:</span> {privateTeamsWords(access)}
      </p>
      <p className="text-xs text-text-muted">{access === "namespace" ? WORDS.withdraw : WORDS.change}</p>
    </div>
  );
}
