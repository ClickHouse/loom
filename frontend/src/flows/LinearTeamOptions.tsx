/**
 * A tracker source of teams' lifecycle options: who reads its private teams' issues, chosen
 * on the add form and shown read-only in Edit items, since the server fixes it at add; and
 * whether an archived issue is kept or retired, on both. "Members of each private team" is
 * offered only where `knowledge.source.list` answers `linear_private_team_members`; every
 * reader of the namespace needs the person's attestation, sent as `private_teams_attested`.
 */
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import {
  ARCHIVED_OPTIONS,
  ARCHIVED_WORDS,
  PRIVATE_TEAMS_ATTESTATION,
  PRIVATE_TEAMS_WORDS as WORDS,
  privateTeamsWords,
  type ArchivedChoice,
  type PrivateAccess,
  type SourceForm,
} from "../lib/knowledgeSources";
import type { SetField } from "./SourceRegistrationFields";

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
