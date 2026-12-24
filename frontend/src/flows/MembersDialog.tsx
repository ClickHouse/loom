import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Dropdown } from "@clickhouse/click-ui/Dropdown";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Label } from "@clickhouse/click-ui/Label";
import { IconButton as ClickIconButton } from "@clickhouse/click-ui/IconButton";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  createGrant,
  revokeGrant,
  approveGrant,
  type GrantEntry,
  type GrantRole,
  isAuthDisabled,
  type PublicGrantCounts,
} from "../api";
import { withdrawRequest } from "../lib/membership";
import { useStore } from "../lib/state";
import { claimGap, holdsAdminGrant, withdrawWords } from "../lib/namespaceUpdate";
import { needsRole, useNamespaceRoleRead } from "../lib/namespaceRole";
import { manageLine } from "../lib/callReason";
import { invalidateShared } from "../lib/sharedReads";
import { toast, toastError, toastErrorLine } from "../components/Toast";
import { confirmAction } from "../components/ConfirmDialog";
import { IconButton } from "../components/IconButton";
import { MenuChoice } from "../components/MenuChoice";
import { MenuTrigger } from "../components/ui/Menu";
import { SubjectHelp } from "../components/SubjectHelp";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { Alert, fieldError, ListTime, Loading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { ListState } from "../components/ui/ListState";
import { humanizeError } from "../lib/errorWords";
import { oneOf } from "../lib/oneOf";
import { isCollectionName, roleWord as kindRoleWord } from "../lib/namespace";
import { allGrants, GRANTS_READ } from "../lib/grantPages";
import { andList, fmtCount, fmtInt, momentAhead } from "../lib/format";
import { MORE_SHOWN, type ShowMoreRows, useShowMore } from "../lib/useShowMore";
import { grantSpellings, mySpellings, namesMe } from "../lib/grantSubject";
import { isAgentSubject, subjectLabel } from "../lib/subjectLabel";
import { PlaceLink } from "../components/ui/PlaceLink";
import { invite, isPersonSpelling, type InviteResult } from "../api/invites";
import { InviteLinks, OpenInvitations } from "../components/Invitations";
import { connectedSourceMayStop, ImportedCopiesNote, useImportedCopies } from "./ImportedCopiesNote";
import { DryRunConfirm } from "./namespaceSettings/DryRunConfirm";
import { NotAppliedError, unknownToServer } from "../lib/notApplied";
import {
  PUBLIC_CHANGED_LINE,
  PUBLIC_DRY_RUN_TITLE,
  PUBLIC_GRANT_ACTION,
  PUBLIC_SUBJECT,
  PUBLIC_TYPED,
} from "../lib/publicGrantWords";
import { PUBLIC_COLLECTION_REASON, publicGrantAllowed } from "../lib/role";

/** The field classes a member reads unmasked, one choice each, for a manager to change; an
 *  admin reads every class, so an admin's row has none. A class the member holds that the
 *  deployment no longer defines is listed too, so it can be cleared. Classes are set here,
 *  on a grant that exists, not when a member is added: adding a person by email may make an
 *  invitation, which holds no grant to list them, and a new member reads no class. */
function FieldClassesMenu({
  who,
  held,
  defined,
  disabled,
  onChange,
}: {
  who: string;
  held: readonly string[];
  defined: readonly string[];
  disabled: boolean;
  onChange: (classes: string[]) => void;
}) {
  const label = `Field classes ${who} reads unmasked`;
  return (
    <Dropdown modal={false}>
      <MenuTrigger disabled={disabled}>
        <IconButton icon="eye" size="sm" label={label} tooltip={label} disabled={disabled} />
      </MenuTrigger>
      <Dropdown.Content align="end" aria-label={label}>
        {[...new Set([...defined, ...held])].map((c) => {
          const on = held.includes(c);
          return (
            <MenuChoice
              key={c}
              checked={on}
              onSelect={() => onChange(on ? held.filter((x) => x !== c) : [...held, c].sort())}
            >
              {c}
            </MenuChoice>
          );
        })}
      </Dropdown.Content>
    </Dropdown>
  );
}

/** What Remove's confirm says: who still gets in once the grant here goes. Sign-in off serves
 *  every request, so it says only that the grant is revoked. */
function removeConfirm(o: {
  toEveryone: boolean;
  who: string;
  name: string;
  org: string;
  signInOff: boolean;
  /** Another grant here, to everyone. */
  everyoneHere: boolean;
  /** The parents whose grants still let them in. */
  through: string[];
  /** Parents being read, or not all read: they may let anyone in. */
  unknownAbove: boolean;
  /** No collection it sits in: a top-level collection. */
  noParents: boolean;
  /** A collection; a namespace's Remove keeps its own words. */
  collection: boolean;
  /** A person's grant where a connected source is listed, or the sources are not known:
   *  the server stops a connected source whose owner no longer holds writer there. */
  sourceMayStop: boolean;
  /** The grant to the public, which opens this collection alone. */
  toPublic?: boolean;
}): { title: string; message: string } {
  if (o.toPublic) {
    const revoked = "The grant here is revoked.";
    return {
      title: `Stop making ${o.name} readable outside the org?`,
      message: o.everyoneHere ? `${revoked} Everyone in ${o.org} can still see it.` : revoked,
    };
  }
  if (o.toEveryone) {
    const title = `Stop sharing ${o.name} with everyone in ${o.org}?`;
    const revoked = "The grant here is revoked.";
    if (o.signInOff) return { title, message: revoked };
    if (o.through.length) {
      return { title, message: `${revoked} Everyone in ${o.org} can still see it through ${andList(o.through)}.` };
    }
    if (o.unknownAbove) return { title, message: `${revoked} A collection it sits in may still let others in.` };
    return {
      title,
      message: o.noParents
        ? `${revoked} Only those named here, and the members of groups named, keep access.`
        : `${revoked} Only those named here or on a parent, and the members of groups named, keep access.`,
    };
  }
  const title = `Remove ${o.who} from ${o.name}?`;
  // The dashboard is not shown who owns a connected source, so the sentence is conditional.
  const stops = o.sourceMayStop ? " If they own a connected source here, it stops and its copies are deleted." : "";
  // A namespace keeps its own words: no parent, and a token's roles may still let them in.
  if (!o.collection) {
    return {
      title,
      message: `Their JWT keeps any org-level roles, but the namespace-specific grant is revoked. They can re-request access later.${stops}`,
    };
  }
  const revoked = "Their grant here is revoked.";
  if (o.signInOff) return { title, message: revoked + stops };
  if (o.everyoneHere) return { title, message: `${revoked} Everyone in ${o.org} can still see it.${stops}` };
  if (o.through.length)
    return { title, message: `${revoked} They can still see it through ${andList(o.through)}.${stops}` };
  if (o.unknownAbove) return { title, message: `${revoked} A collection it sits in may still let them in.${stops}` };
  return { title, message: revoked + stops };
}

/** The classes the person of row `r` still reads unmasked in `rows`, the grants read back
 *  after a write that listed `classes`, beyond those. */
function keptClasses(rows: readonly GrantEntry[], r: GrantEntry, classes: readonly string[]): string[] {
  const theirs = grantSpellings(r);
  const now = rows.find((x) => grantSpellings(x).some((s) => theirs.includes(s)));
  return (now?.field_classes ?? []).filter((c) => !classes.includes(c));
}

/** What a class change says: `who` reads `what` unmasked, and `kept`, the classes their
 *  grant under another spelling (`also`) still lists; null when those are not known. */
function sayClasses(who: string, what: string, also: string, kept: readonly string[] | null) {
  if (kept === null) {
    toast(`${who}'s grant lists ${what}; their grant as ${also} may list more`, "info");
  } else if (kept.length) {
    const them = kept.length > 1 ? "them" : "it";
    toast(
      `${who} still reads ${andList(kept)} unmasked: their grant as ${also} lists ${them}. Remove ${who} and add them again to clear ${them}.`,
      "info",
      { stays: true },
    );
  } else {
    toast(`${who} reads ${what} unmasked`, "ok");
  }
}

/** A change that says what the next read of the grants shows, made on namespace `key`. */
interface ReadBack {
  key: string;
  say: (rows: GrantEntry[] | null) => void;
}

/** Answers each change waiting in `waiting` with `rows`, the grants read on `key`; one made
 *  on another namespace with null. */
function answerReadBacks(waiting: ReadBack[], key: string, rows: GrantEntry[] | null): void {
  for (const w of waiting.splice(0)) w.say(w.key === key ? rows : null);
}

/** What a revoke of everyone or the public withholds: each place the caller reads whose rows
 *  were written from here, by title, with its estimated rows and whether all of them were
 *  counted, and whether more places were cut. */
type Withheld = { places: { title: string; rows: number; counted: boolean }[]; truncated: boolean };

/** Names each of `namespaces` by its collection title, loaded on demand as the boot loads it:
 *  only when there is a place to name. */
async function placeTitles(org: string, namespaces: readonly string[]): Promise<(ns: string) => string> {
  if (!namespaces.length) return (ns) => ns;
  const places = await import("../lib/collectionPlaces");
  const page = await places.sharedCollections(org).catch(() => null);
  return (ns) => places.collectionTitleOf(ns, page?.collections ?? null, null);
}

/** The revoke's dry run; "unsupported" from a server a release behind, which cannot count it
 *  yet and refuses the dry run with nothing revoked; null when it failed. Either way the
 *  revoke is still allowed, since it only narrows who reads. */
async function previewWithheld(
  org: string,
  namespace: string,
  subject: string,
): Promise<Withheld | "unsupported" | null> {
  try {
    const reply = await revokeGrant({ org, namespace }, subject, { dryRun: true });
    const listed = reply.withheld ?? [];
    const title = await placeTitles(
      org,
      listed.map((w) => w.namespace),
    );
    return {
      places: listed.map((w) => ({ title: title(w.namespace), rows: w.rows, counted: w.counted !== false })),
      truncated: !!reply.withheld_truncated,
    };
  } catch (e) {
    return unknownToServer(e, "dry_run") ? "unsupported" : null;
  }
}

/** How many rows of a place the confirm names: its estimate, a lower bound while one of the
 *  place's entries is not counted yet, or none at all before any count. The noun is "row" for
 *  one row either way, and the sentence after it is singular too. */
function rowsWords(p: Pick<Withheld["places"][number], "rows" | "counted">): string {
  const noun = p.rows === 1 ? "row" : "rows";
  if (p.counted) return `About ${fmtInt(p.rows)} ${noun}`;
  return p.rows ? `At least ${fmtInt(p.rows)} ${noun}` : "Some rows";
}

/** The sentences Remove's confirm adds for what a revoke withholds, each after a space. */
function withheldWords(w: Withheld | "unsupported" | null, name: string): string {
  if (w === "unsupported") return " This server cannot count the rows this hides yet.";
  if (w === null) return " The rows this hides could not be counted.";
  const lines = w.places.map((p) => {
    const [verb, pronoun] = p.rows === 1 ? ["was", "it"] : ["were", "them"];
    return ` ${rowsWords(p)} in ${p.title} ${verb} written from ${name}; after this only people who can still read ${name} see ${pronoun}.`;
  });
  if (w.truncated) lines.push(" The same holds in more places.");
  return lines.join("");
}

/** Why a place's rows stay withheld from a public grant, by the removal rule they were
 *  written under: everyone in the org read the namespace they came from, by a grant to
 *  everyone or as org-readable code. A public grant lapses no other rule's entries: a
 *  `default_label` or `public` one holds while the label or the public grant it rests on
 *  does. */
const WITHHELD_RULE_WORDS: Readonly<Record<string, string>> = {
  everyone: "written from places shared with everyone in the org",
  org_readable: "written from code everyone in the org reads",
};

/** A place's withheld rows by rule (`by_rule`), in words, a rule with no words by its name;
 *  a rule no count has estimated yet adds nothing. */
const byRuleWords = (byRule: Readonly<Record<string, number>> = {}): string[] =>
  Object.entries(byRule).flatMap(([rule, n]) =>
    n > 0 ? [`${fmtInt(n)} ${WITHHELD_RULE_WORDS[rule] ?? `by rule ${rule.replaceAll("_", " ")}`}`] : [],
  );

/** What a public grant's dry run counts, one line each, with its places by title and each
 *  place's withheld rows by rule. A count this dashboard has no words for is shown by name. */
export function publicPreviewLines(p: PublicGrantCounts, title: (ns: string) => string): string[] {
  const named = new Set(["items_readable", "rows_readable", "shadow_rows_withheld"]);
  const names = p.feeding_sources.map((f) => f.name);
  return [
    `${fmtInt(p.items_readable)} ${p.items_readable === 1 ? "item becomes" : "items become"} readable outside the org.`,
    `${fmtInt(p.rows_readable)} ${p.rows_readable === 1 ? "row becomes" : "rows become"} readable outside the org.`,
    names.length
      ? `Sources that write into it: ${andList(p.feeding_sources_truncated ? [...names, "more"] : names)}.`
      : "No source writes into it.",
    ...p.lapsed_withheld.map((w) => {
      const rules = byRuleWords(w.by_rule);
      return `${rowsWords({ rows: w.rows, counted: w.counted !== false })} in ${title(w.namespace)} ${w.rows === 1 ? "stays" : "stay"} withheld from readers outside the org${rules.length ? `: ${andList(rules)}` : ""}.`;
    }),
    ...(p.lapsed_withheld_truncated ? ["More places hold such rows than shown."] : []),
    ...(p.shadow_rows_withheld
      ? [
          `${fmtCount(p.shadow_rows_withheld, "row")} written from places the public does not read ${p.shadow_rows_withheld === 1 ? "stays" : "stay"} withheld.`,
        ]
      : []),
    ...Object.entries(p).flatMap(([key, n]) =>
      typeof n === "number" && !named.has(key) ? [`${key.replaceAll("_", " ")}: ${fmtInt(n)}`] : [],
    ),
  ];
}

// A server without `dry_run` or `preview_sha256` refuses the key (422 `UNKNOWN_ARGUMENT`) and
// changes nothing, so an answer never names one as not applied: that refusal is the grant
// not applied.
const PUBLIC_NOT_APPLIED = { governance: true, labels: { subject: "a grant readable outside the org" } };

/** Grant readable outside the org…: a grant of the collection to `public`, as viewer, after a
 *  dry run of what it opens, confirmed with the dry run's hash. `allowed`: the caller is a
 *  collection admin who is also an org admin, or a platform admin; anyone else sees the
 *  control disabled with who may use it. A restricted collection is refused by the server,
 *  in its words, and a server a release behind as not applied. */
function PublicGrant({
  org,
  namespace,
  allowed,
  onGranted,
}: {
  org: string;
  namespace: string;
  allowed: boolean;
  onGranted: () => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [asked, setAsked] = useState<{ hash: string; lines: string[]; counts: PublicGrantCounts } | null>(null);
  const id = { org, namespace };

  /** One create of the grant to the public, which a server a release behind refuses. */
  const send = (opts: { dryRun?: boolean; previewSha256?: string }) =>
    createGrant(id, PUBLIC_SUBJECT, "viewer", opts).catch((e: unknown) => {
      throw unknownToServer(e, "dry_run") || unknownToServer(e, "preview_sha256")
        ? new NotAppliedError("grants.create", ["subject"], PUBLIC_NOT_APPLIED)
        : e;
    });

  const dryRun = async () => {
    const p = (await send({ dryRun: true })).preview;
    if (!p) throw new Error("This server answered no dry run; nothing was granted.");
    const title = await placeTitles(
      org,
      p.lapsed_withheld.map((w) => w.namespace),
    );
    setAsked({ hash: p.preview_sha256, lines: publicPreviewLines(p, title), counts: p });
  };

  const start = async () => {
    setBusy(true);
    setError(null);
    try {
      await dryRun();
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(false);
    }
  };

  const confirm = async (hash: string) => {
    const a = (await send({ previewSha256: hash })).applied;
    toast(
      a
        ? `Readable outside the org: ${fmtCount(a.items_readable, "item")} and ${fmtCount(a.rows_readable, "row")}.`
        : "Readable outside the org.",
      "ok",
    );
    setAsked(null);
    onGranted();
  };

  return (
    <div className="mt-4 space-y-2 border-t border-border pt-4">
      <Unavailable reason={allowed ? null : PUBLIC_COLLECTION_REASON}>
        <BusyButton
          type="secondary"
          htmlType="button"
          busy={busy}
          disabled={asked !== null}
          onClick={() => void start()}
        >
          {PUBLIC_GRANT_ACTION}
        </BusyButton>
      </Unavailable>
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {asked && (
        <section aria-label={PUBLIC_DRY_RUN_TITLE} className="space-y-1">
          <h3 className="m-0 text-sm font-medium">{PUBLIC_DRY_RUN_TITLE}</h3>
          <DryRunConfirm
            subject={{ kind: "collection", org, collection: namespace, address: namespace }}
            preview={{ hash: asked.hash, counts: [], answer: { ...asked.counts } }}
            changedLine={PUBLIC_CHANGED_LINE}
            body={
              <ul className="m-0 list-none space-y-0.5 p-0 text-sm">
                {asked.lines.map((line) => (
                  <li key={line}>{line}</li>
                ))}
              </ul>
            }
            confirm={confirm}
            rerun={dryRun}
            cancel={() => setAsked(null)}
          />
        </section>
      )}
    </div>
  );
}

/** A row's Remove: the grant to everyone is no member, so removing it stops sharing. */
function removeLabel(subject: string, org: string): string {
  return subject === "everyone" ? `Stop sharing with everyone in ${org}` : `Remove ${subjectLabel(subject, org)}`;
}

/** A row's name: the subject as a person reads it, with the subject itself beneath when the
 *  two differ. */
function SubjectName({ r, me, org }: { r: GrantEntry; me: readonly string[]; org: string }) {
  const label = subjectLabel(r.subject, org);
  return (
    <>
      {/* Wrapped, not cut: a long subject (an email on a request) is read whole. */}
      <div className="break-all text-sm">
        {label}
        {namesMe(r, me) && <span className="ml-2 text-xs text-text-muted">(you)</span>}
      </div>
      {label !== r.subject && <div className="break-all font-mono text-xs text-text-muted">{r.subject}</div>}
    </>
  );
}

/** A members list drawn a step at a time: rows by subject, each focusing its first control,
 *  else itself. */
const MEMBER_ROWS: ShowMoreRows<GrantEntry> = {
  key: (r) => r.subject,
  rows: (list) =>
    [...(list?.querySelectorAll<HTMLLIElement>(":scope > li[data-subject]") ?? [])].map((li) => [
      li.dataset.subject ?? "",
      li.querySelector<HTMLElement>("button") ?? li,
    ]),
};

/** Show more under a list drawn a step at a time. */
function MoreButton({ label, onClick }: { label: string | null; onClick: () => void }) {
  if (!label) return null;
  return (
    <Button type="empty" htmlType="button" onClick={onClick}>
      {label}
    </Button>
  );
}

/** Who else can see a collection through one of the collections it sits in: read-only. */
export interface InheritedAccess {
  /** The parent's name, which keys its section; "" for the one entry that is no parent the
   *  person can open (one they cannot, or the parents when their grants failed to read). */
  namespace: string;
  /** The parent's title, or words for the "" entry. */
  title: string;
  /** Its grants; null when there are none to show (`note` says why). */
  rows: GrantEntry[] | null;
  /** More grants followed than were read. */
  cut?: boolean;
  /** Said in place of the rows when there are none to show; "Its members couldn't be read."
   *  when unset. */
  note?: string;
  /** Shows the parent (`namespace`) in the Library, on a plain click of its link. */
  onOpen?: () => void;
}

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** "code" switches the dialog to repository mode: members are readers (viewer only);
   *  maintainers (admin) are named by an org admin or a maintainer of it. */
  kind?: string;
  /** A human name for the namespace — for a code index "owner/name @ branch"
   *  — shown in the heading with the identifier beneath it, so the approver
   *  reads where access is being asked for (nothing in the heading truncates). */
  label?: string;
  /** The same requester's pending requests on the other branches of this repository, by
   *  subject. Approve / Reject here applies to every one of them in one go — one request
   *  per person and repository is what the approver decides on, never a branch at a time.
   *  */
  pendingElsewhere?: Record<string, { namespace: string; label: string }[]>;
  /** Fires after the dialog changes who holds a grant: an add, a role change, a removal, an
   *  approval or a rejection. Withdrawing one's own request changes no live grant. */
  onChanged?: () => void;
  /** Whether the caller may change the members, when the page knows it: a collection's role
   *  from `collection.list`, the gate's own answer (it reaches through parents and groups,
   *  and no token claim reaches a collection). Unset: the token's claims and the caller's
   *  own grant decide. */
  manage?: boolean;
  /** A collection's parents, nearest first, and who can see it through each: listed under
   *  its own members, read-only, since they are changed on the parent. Null while they are
   *  read: the dialog says nothing of an empty list until it knows who else can see it. */
  inherited?: InheritedAccess[] | null;
  /** Where the focus goes as the dialog closes; unset, back to the control that opened it. */
  onCloseAutoFocus?: (e: Event) => void;
  /** Open on the add field, for an Invite button: the members list stays above it. */
  startAdding?: boolean;
}

/** A collection holds documents: its roles say what they let one do with them. */
const COLLECTION_ROLES: Array<{ value: GrantRole; label: string; desc: string }> = [
  { value: "viewer", label: "Viewer", desc: "Read its documents" },
  { value: "writer", label: "Writer", desc: "Read, add, move and delete documents, and add collections inside" },
  {
    value: "admin",
    label: "Admin",
    desc: "What a writer does, and manage its members and sources, move it and delete it",
  },
];

// The longest reason grants.create takes.
const GRANT_REASON_MAX = 500;

// The add field's error and help, which its description names.
const ADD_ERROR_ID = "add-member-error";
const ADD_HELP_ID = "add-member-help";
const EXPIRES_ID = "add-member-expires";
const EXPIRES_HELP_ID = "add-member-expires-help";

/** Tomorrow in UTC, as a date input holds it: the first day a new grant can end on. */
function tomorrowUtc(): string {
  return new Date(Date.now() + 86_400_000).toISOString().slice(0, 10);
}

const ROLES: Array<{ value: GrantRole; label: string; desc: string }> = [
  { value: "viewer", label: "Viewer", desc: "Read only" },
  { value: "writer", label: "Writer", desc: "Read and contribute memories" },
  { value: "admin", label: "Admin", desc: "Manage members + settings + delete" },
];

export function MembersDialog({
  open,
  onOpenChange,
  org,
  namespace,
  kind,
  label,
  pendingElsewhere,
  onChanged,
  manage,
  inherited = [],
  onCloseAutoFocus,
  startAdding = false,
}: Props) {
  const whoami = useStore((s) => s.whoami);
  // The role the token holds here by its claim, which the grant list does not carry: a scoped
  // or delegated token's own, or a flat admin claim's where no grant row caps it.
  const roleRead = useNamespaceRoleRead(namespace);
  const held = roleRead.role;
  const isCode = kind === "code";
  // A collection is also shared with a group, an agent or everyone (`grants.create`).
  const isCollection = isCollectionName(namespace);
  // A code index has two roles: readers (viewer) and maintainers (admin); an org admin or a
  // maintainer of it names a maintainer (the server enforces the ceiling — ROLE_CEILING).
  const roles = isCollection
    ? COLLECTION_ROLES
    : isCode
      ? ROLES.filter((r) => r.value === "viewer" || r.value === "admin").map((r) =>
          r.value === "viewer"
            ? { ...r, label: "Reader", desc: "Read the index (read-only)" }
            : { ...r, label: "Maintainer", desc: "Approve readers, set how people join" },
        )
      : ROLES;
  const roleValues = roles.map((r) => r.value);
  const [rows, setRows] = useState<GrantEntry[] | null>(null);
  // The field classes a grant may list, which the grant list names.
  const [defined, setDefined] = useState<string[]>([]);
  // More members followed than the pages read.
  const [cut, setCut] = useState(false);
  const [adding, setAdding] = useState(startAdding);
  const [newSubject, setNewSubject] = useState("");
  // The invitations adds made, newest first, each with its link to copy (Loom keeps only its
  // hash, so a link taken off the screen is gone), shown only on the namespace it was made
  // for (`key`).
  const [sent, setSent] = useState<{ key: string; email: string; result: InviteResult }[]>([]);
  // Invitations made here; a change reads the open ones again.
  const [invited, setInvited] = useState(0);
  // A code index has no writer role, so its default must be one the select offers; a
  // collection is shared to read unless its admin picks more.
  const defaultRole: GrantRole = isCode || isCollection ? "viewer" : "writer";
  // A role as this namespace names it: a repository's are reader and maintainer.
  const roleWord = (role: string) => kindRoleWord(kind, role);
  const [newRole, setNewRole] = useState<GrantRole>(defaultRole);
  // The day the new grant ends ("" for never) and why it is given.
  const [newExpires, setNewExpires] = useState("");
  const [newReason, setNewReason] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  // Bumped after a mutation to re-read the grants; the effect owns every load, so a
  // response for a namespace the dialog has left is dropped instead of shown.
  const [reloadSeq, setReloadSeq] = useState(0);
  const load = () => setReloadSeq((n) => n + 1);
  // The changes waiting on the next read of the grants to say what it shows. A read that
  // fails, or none as the dialog closes, answers them null.
  const readBacks = useRef<ReadBack[]>([]);
  // The re-read after a change keeps the members on screen, marked busy, and so does a
  // failed one; a failed first read is said as one, with Retry, never as "no members".
  // Another namespace resets during render, so its members (and their actions) never
  // paint under the new one.
  const [refreshing, setRefreshing] = useState(false);
  const [loadError, setLoadError] = useState<unknown>(null);
  const rowsKey = `${org}/${namespace}`;
  const [rowsFor, setRowsFor] = useState(rowsKey);
  if (rowsFor !== rowsKey) {
    setRowsFor(rowsKey);
    setRows(null);
    setCut(false);
    setLoadError(null);
  }

  useEffect(() => {
    if (!open) {
      answerReadBacks(readBacks.current, "", null);
      return;
    }
    let live = true;
    // A read of many pages stops when the dialog closes, moves or reads again.
    const ctl = new AbortController();
    setRefreshing(true);
    setLoadError(null);
    allGrants({ org, namespace }, ctl.signal)
      .then((r) => {
        if (!live) return;
        setRows(r.rows);
        setCut(!!r.cut);
        setDefined(r.defined ?? []);
        answerReadBacks(readBacks.current, `${org}/${namespace}`, r.rows);
      })
      .catch((e) => {
        if (!live) return;
        setLoadError(e);
        answerReadBacks(readBacks.current, "", null);
      })
      .finally(() => {
        if (live) setRefreshing(false);
      });
    return () => {
      live = false;
      ctl.abort();
    };
  }, [open, org, namespace, reloadSeq]);

  // The person under every spelling a grant here or on a parent ties to whoami's.
  const me = mySpellings(whoami?.subject || "", [...(rows ?? []), ...(inherited ?? []).flatMap((p) => p.rows ?? [])]);
  const myRow = rows?.find((r) => namesMe(r, me));
  const canManage = manage ?? holdsAdminGrant(whoami, myRow, held);
  // What a change of members does to the documents imported here, read at each open for
  // whoever can make one.
  const copies = useImportedCopies(org, namespace, open && canManage);
  // Named by its label (a repository's "owner/name @ branch", a collection's title), else
  // by its address.
  const name = label ?? namespace;
  // A scoped token with no grant here may be an admin the client cannot see; a grant of its own caps it.
  // A flat admin claim that no grant row caps is told why its role here is unknown, while it is.
  const manageReason =
    canManage || rows === null
      ? null
      : manage === false
        ? needsRole("admin", name, whoami)
        : (claimGap(whoami, myRow, roleRead, namespace, name, isCode ? "a maintainer" : undefined) ??
          manageLine(whoami, !!myRow, isCode, name, held));

  const onAdd = async () => {
    const subj = newSubject.trim();
    // Enter while an add is in flight would make a second invitation and email.
    if (!subj || busy === "__add__") return;
    // A grant to the public takes its dry run first, which its own control runs.
    if (isCollection && subj.toLowerCase() === PUBLIC_SUBJECT) {
      setErr(PUBLIC_TYPED);
      return;
    }
    setBusy("__add__");
    setErr(null);
    try {
      // A person by handle or email goes through grants.invite, which grants at once or
      // answers a link; a link carries no expiry or reason, so the server refuses one sent
      // with them. Any other principal is granted as typed.
      const expiresAt = newExpires ? `${newExpires}T00:00:00Z` : null;
      const reason = newReason.trim();
      if (isPersonSpelling(subj)) {
        const out = await invite({ org, namespace }, subj, newRole, { expiresAt, reason });
        if (out.outcome === "invited") {
          // The link stays on screen to copy, and the add field open for the next person.
          setSent((s) => [{ key: rowsKey, email: subj, result: out }, ...s]);
          setInvited((n) => n + 1);
          setNewSubject("");
          return;
        }
        const told = out.emailed ? ", and emailed them" : "";
        toast(`Added ${subjectLabel(out.subject, org)} as ${roleWord(newRole)}${told}`, "ok");
      } else {
        await createGrant({ org, namespace }, subj, newRole, { expiresAt, reason });
        toast(`Added ${subjectLabel(subj, org)} as ${roleWord(newRole)}`, "ok");
      }
      setNewSubject("");
      setNewRole(defaultRole);
      setNewExpires("");
      setNewReason("");
      setAdding(false);
      load();
      onChanged?.();
    } catch (e) {
      setErr(humanizeError(e));
    } finally {
      setBusy(null);
    }
  };

  const onChangeRole = async ({ subject, expires_at, reason }: GrantEntry, role: GrantRole) => {
    setBusy(subject);
    try {
      // The role Select is the one deliberate "lower this member" control;
      // it says so to the server. onAdd never does. The grant keeps its end and reason.
      await createGrant({ org, namespace }, subject, role, { replace: true, expiresAt: expires_at, reason });
      toast(`${subjectLabel(subject, org)} → ${roleWord(role)}`, "ok");
      load();
      onChanged?.();
    } catch (e) {
      toastError("Update failed", e);
    } finally {
      setBusy(null);
    }
  };

  const onSetClasses = async (r: GrantEntry, classes: string[]) => {
    setBusy(r.subject);
    try {
      // The same role again: only the classes change, on the grant under `r.subject`.
      await createGrant({ org, namespace }, r.subject, r.role, { fieldClasses: classes });
      const who = subjectLabel(r.subject, org);
      const what = classes.length ? andList(classes) : "no classed field";
      const also = andList(r.also ?? []);
      // The row lists the classes of each spelling's grant, and the write changes one: a
      // class that a grant under another spelling lists stays, which the grants read back
      // next show.
      if (r.also?.length) {
        readBacks.current.push({
          key: rowsKey,
          say: (back) => sayClasses(who, what, also, back && keptClasses(back, r, classes)),
        });
      } else {
        sayClasses(who, what, also, []);
      }
      load();
      onChanged?.();
    } catch (e) {
      toastError("Update failed", e);
    } finally {
      setBusy(null);
    }
  };

  // `replace` writes the grant as sent: with no expiry, it lasts until it is revoked.
  const onKeepAccess = async ({ subject, role, reason }: GrantEntry) => {
    setBusy(subject);
    try {
      await createGrant({ org, namespace }, subject, role, { replace: true, reason });
      toast(`${subjectLabel(subject, org)} keeps ${roleWord(role)} access with no end date`, "ok");
      load();
      onChanged?.();
    } catch (e) {
      toastError("Update failed", e);
    } finally {
      setBusy(null);
    }
  };

  const onRemove = async (subject: string) => {
    const signInOff = isAuthDisabled();
    // Who still lets them in: a grant to everyone here, else a parent whose grants name them
    // under any spelling, or name everyone.
    const theirs = grantSpellings(rows?.find((r) => r.subject === subject) ?? { subject });
    const reaches = (list: GrantEntry[] | null | undefined) =>
      !!list?.some(
        (x) =>
          x.status === "active" && (x.subject === "everyone" || grantSpellings(x).some((sp) => theirs.includes(sp))),
      );
    const everyoneHere = !!rows?.some((x) => x.status === "active" && x.subject === "everyone");
    const through = (inherited ?? []).filter((p) => reaches(p.rows)).map((p) => p.title);
    // Parents still being read (null), or one whose grants were not all read (unread,
    // hidden, or cut), may let anyone in.
    const unknownAbove = inherited === null || inherited.some((p) => p.rows === null || p.cut);
    const who = subjectLabel(subject, org);
    // The grant to everyone is no member: removing it narrows the collection to who is named.
    const toEveryone = subject === "everyone";
    const toPublic = subject === PUBLIC_SUBJECT;
    // A revoke of everyone or the public hides, in place, what was written from here into
    // places they read: a dry run counts it first, with the row busy so a second click starts
    // no second count. Sign-in off serves every request.
    const previews = (toEveryone || toPublic) && !signInOff;
    if (previews) setBusy(subject);
    const withheld = previews ? await previewWithheld(org, namespace, subject) : undefined;
    const confirm = removeConfirm({
      toEveryone,
      who,
      name,
      org,
      signInOff,
      everyoneHere,
      through,
      unknownAbove,
      noParents: inherited !== null && inherited.length === 0,
      collection: isCollection,
      toPublic,
      // Only a signed-in person owns a connected source, never a group, an agent or a
      // service account; the grant to everyone has its own words.
      sourceMayStop: !subject.startsWith("group:") && !isAgentSubject(subject) && connectedSourceMayStop(copies),
    });
    if (
      !(await confirmAction({
        title: confirm.title,
        message: withheld === undefined ? confirm.message : confirm.message + withheldWords(withheld, name),
        confirmLabel: toEveryone ? "Stop sharing" : "Remove",
        danger: true,
      }))
    ) {
      if (previews) setBusy(null);
      return;
    }
    setBusy(subject);
    try {
      await revokeGrant({ org, namespace }, subject);
      toast(
        toEveryone
          ? `Stopped sharing with everyone in ${org}`
          : toPublic
            ? `Stopped making ${name} readable outside the org`
            : `Removed ${who}`,
        "ok",
      );
      load();
      onChanged?.();
    } catch (e) {
      toastError("Remove failed", e);
    } finally {
      setBusy(null);
    }
  };

  /** Every namespace the decision applies to: this one plus the requester's
   * pending siblings (one decision per person and repository). */
  const targetsFor = (subject: string): { namespace: string; label: string }[] => [
    { namespace, label: label ?? namespace },
    ...(pendingElsewhere?.[subject] ?? []),
  ];

  const onApprove = async (subject: string, decision: "approve" | "reject") => {
    const targets = targetsFor(subject);
    setBusy(subject);
    let ok = 0;
    let firstError: unknown = null;
    for (const t of targets) {
      try {
        await approveGrant({ org, namespace: t.namespace }, subject, decision);
        ok++;
      } catch (e) {
        firstError ??= e;
      }
    }
    const verb = decision === "approve" ? "Approved" : "Rejected";
    const who = subjectLabel(subject, org);
    if (ok === targets.length) {
      toast(targets.length > 1 ? `${verb} ${who} on ${ok} branches` : `${verb} ${who}`, "ok");
    } else if (ok === 0) {
      toastError(`Couldn't ${decision} ${who}`, firstError);
    } else {
      const msg = `${verb} ${who} on ${ok} of ${targets.length} branches; the rest failed: ${humanizeError(firstError, { bare: true })}`;
      toastErrorLine(msg, firstError);
    }
    setBusy(null);
    load();
    if (ok > 0) onChanged?.();
  };

  type PendingEntry = GrantEntry & { requested_role: GrantRole };
  const isPending = (r: GrantEntry) => r.status === "pending" || !!r.pending_role;
  // A member whose request for more waits holds their role meanwhile: listed as a member too.
  const activeRows = (rows || []).filter((r) => r.status !== "pending");
  const pendingRows: PendingEntry[] = (rows || []).filter(isPending).map((r) => ({
    ...r,
    requested_role: r.pending_role || r.role,
  }));

  const addLabel = isCode ? "Add reader" : "Add member";
  const inheritedSeen = (inherited ?? []).some((p) => p.rows === null || p.rows.some((r) => r.status === "active"));
  // Up to GRANTS_READ grants are read, so the counts and "(you)" cover them; the rows are
  // drawn a step at a time.
  const members = useShowMore(activeRows, MORE_SHOWN, MEMBER_ROWS);
  const pending = useShowMore(pendingRows, MORE_SHOWN, MEMBER_ROWS);

  return (
    <Modal
      open={open}
      onOpenChange={(v) => {
        if (!v) {
          // The next open, if the caller keeps the dialog mounted, starts where this one did.
          setAdding(startAdding);
          setErr(null);
          setSent([]);
        }
        onOpenChange(v);
      }}
      title={`${isCode ? "Readers of" : "Members of"} ${label ?? namespace}`}
      // A repository's address under its label; a collection's `col-…` address is shown nowhere.
      description={label && !isCollection ? namespace : undefined}
      className="w-full max-w-[600px]"
      onCloseAutoFocus={onCloseAutoFocus}
    >
      <div data-testid="members-body" aria-busy={(rows !== null && refreshing) || undefined}>
        {isAuthDisabled() && (
          <p className="mb-3 text-sm text-text-muted">
            Sign-in is off: everyone who can reach this server can see it, whoever is listed here.
          </p>
        )}
        {rows === null && loadError === null && <Loading label={isCode ? "Loading readers" : "Loading members"} />}
        {loadError !== null && rows === null && (
          <ListState kind="error" things={isCode ? "readers" : "members"} error={loadError} onRetry={load} />
        )}
        {loadError !== null && rows !== null && (
          <div className="mb-3 text-xs text-text-muted" role="status">
            {`Couldn't refresh the ${isCode ? "readers" : "members"}; showing the last read.`}
          </div>
        )}
        {rows !== null && rows.length === 0 && inherited !== null && (
          <div className={`text-center text-sm text-text-muted ${inherited.length > 0 ? "py-3" : "py-8"}`}>
            {/* Seen through a parent only when one names someone, or may (unread or hidden). */}
            {inheritedSeen
              ? "No one is named here; who can see it comes from the collections it sits in."
              : "No members yet."}
            {/* While the add field is open, the Add button it names is hidden. */}
            {canManage &&
              !adding &&
              ` Click ${addLabel} below to ${inheritedSeen ? "name someone here" : "invite the first one"}.`}
          </div>
        )}
        {cut && (
          <p className="mb-3 text-xs text-text-muted">{`Only the first ${fmtInt(GRANTS_READ)} grants were read.`}</p>
        )}
        {canManage && (
          <OpenInvitations
            key={rowsKey}
            scope={{ org, namespace }}
            version={invited}
            onJoined={load}
            onClosed={(inviteId) => setSent((s) => s.filter((x) => x.result.invite_id !== inviteId))}
            roleWord={roleWord}
          />
        )}
        {pendingRows.length > 0 && (
          <div className="mb-4">
            <div className="mb-2 text-xs font-medium text-info">{`Pending requests (${fmtInt(pendingRows.length)})`}</div>
            <ul ref={pending.list} className="space-y-1">
              {pending.shown.map((r) => {
                const sinceDate = r.pending_since || r.granted_at;
                const hasBase = !!r.pending_role && r.role !== r.requested_role;
                const elsewhere = pendingElsewhere?.[r.subject] ?? [];
                const targets = targetsFor(r.subject).length;
                return (
                  <li
                    key={`p-${r.subject}`}
                    data-subject={r.subject}
                    tabIndex={-1}
                    className="flex items-center gap-3 rounded-lg border border-info/40 bg-info/10 p-2.5"
                  >
                    <RoleIcon role={r.requested_role} word={roleWord(r.requested_role)} />
                    <div className="min-w-0 flex-1">
                      <SubjectName r={r} me={me} org={org} />
                      <div className="text-xs text-text-muted">
                        {hasBase ? (
                          <>
                            currently <span className="font-medium">{roleWord(r.role)}</span> · requesting{" "}
                            <span className="font-medium">{roleWord(r.requested_role)}</span>
                          </>
                        ) : (
                          <>
                            requested <span className="font-medium">{roleWord(r.requested_role)}</span>
                          </>
                        )}{" "}
                        · <ListTime time={sinceDate} quiet />
                        {elsewhere.length > 0 && (
                          <div className="mt-0.5 break-words">
                            also waiting on {elsewhere.map((t) => t.label).join(", ")} — one decision covers all
                          </div>
                        )}
                      </div>
                    </div>
                    {!namesMe(r, me) || canManage ? (
                      <>
                        <Unavailable
                          reason={manageReason}
                          tip={targets > 1 ? `Also approves: ${elsewhere.map((t) => t.label).join(", ")}` : undefined}
                        >
                          <Button
                            type="secondary"
                            htmlType="button"
                            onClick={() => onApprove(r.subject, "approve")}
                            disabled={busy === r.subject}
                          >
                            {`Approve as ${roleWord(r.requested_role)}${targets > 1 ? ` on ${targets} branches` : ""}`}
                          </Button>
                        </Unavailable>
                        <Unavailable reason={manageReason}>
                          <Button
                            type="empty"
                            htmlType="button"
                            onClick={() => onApprove(r.subject, "reject")}
                            disabled={busy === r.subject}
                          >
                            Reject
                          </Button>
                        </Unavailable>
                      </>
                    ) : (
                      <Button
                        type="secondary"
                        htmlType="button"
                        onClick={async () => {
                          if (
                            !(await confirmAction({
                              title: `Withdraw your ${roleWord(r.requested_role)} request on ${name}?`,
                              // Reading the members takes a role held here, a claim no grant caps
                              // (a `*` claim, platform authority), the creator's grant of a
                              // delegated token or of a service account that inherits it, or an
                              // org-readable repository: withdrawing keeps each.
                              message: withdrawWords({ held: true, kind }),
                              confirmLabel: "Withdraw",
                            }))
                          )
                            return;
                          setBusy(r.subject);
                          try {
                            await withdrawRequest(org, namespace);
                            toast(`Withdrew ${roleWord(r.requested_role)} request`, "ok");
                            // The shared list_mine read still holds the request, which the
                            // pending-request notice and the picker show.
                            invalidateShared("mine:");
                            load();
                          } catch (e) {
                            toastError("Cancel failed", e);
                          } finally {
                            setBusy(null);
                          }
                        }}
                        disabled={busy === r.subject}
                      >
                        Withdraw
                      </Button>
                    )}
                  </li>
                );
              })}
            </ul>
            <MoreButton label={pending.moreLabel} onClick={pending.showMore} />
          </div>
        )}
        {activeRows.length > 0 && (
          <div className="space-y-1">
            {(pendingRows.length > 0 || activeRows.length > MORE_SHOWN) && (
              <div className="mb-1 text-xs font-medium text-text-muted">
                {`${isCode ? "Readers" : "Members"} (${fmtInt(activeRows.length)})`}
              </div>
            )}
            <ul ref={members.list} className="space-y-1">
              {members.shown.map((r) => (
                <li
                  key={r.subject}
                  data-subject={r.subject}
                  tabIndex={-1}
                  className="flex items-center gap-3 rounded-lg p-2.5 hover:bg-surface-2"
                >
                  <RoleIcon role={r.role} word={roleWord(r.role)} />
                  <div className="min-w-0 flex-1">
                    <SubjectName r={r} me={me} org={org} />
                    <div className="text-xs text-text-muted">
                      {/* A request for more rewrites the row as the requester's, from the time they asked;
                          an admin who changes the role while it waits writes the row as theirs. */}
                      {r.pending_role && r.granted_by === r.subject ? (
                        <>
                          Asked for {roleWord(r.pending_role)} <ListTime time={r.pending_since || r.granted_at} quiet />
                        </>
                      ) : (
                        <>
                          Granted <ListTime time={r.granted_at} quiet /> by {r.granted_by}
                          {r.role !== "admin" && !!r.field_classes?.length && (
                            <> · reads {andList(r.field_classes)} unmasked</>
                          )}
                          {r.pending_role && (
                            <>
                              {" "}
                              · asked for {roleWord(r.pending_role)}{" "}
                              {r.pending_since && <ListTime time={r.pending_since} quiet />}
                            </>
                          )}
                        </>
                      )}
                      {r.expires_at && <> · ends {momentAhead(r.expires_at)}</>}
                    </div>
                    {r.reason && <div className="truncate text-xs text-text-muted">{r.reason}</div>}
                  </div>
                  {canManage && !namesMe(r, me) ? (
                    <>
                      {r.subject !== PUBLIC_SUBJECT && r.role !== "admin" && defined.length > 0 && (
                        // The public reads no field class unmasked: the server refuses a public
                        // grant that lists one.
                        <FieldClassesMenu
                          who={subjectLabel(r.subject, org)}
                          held={r.field_classes ?? []}
                          defined={defined}
                          disabled={busy === r.subject}
                          onChange={(classes) => onSetClasses(r, classes)}
                        />
                      )}
                      {r.expires_at && (
                        <IconButton
                          icon="calendar"
                          size="sm"
                          label={`Remove the end date of ${subjectLabel(r.subject, org)}'s access`}
                          onClick={() => onKeepAccess(r)}
                          disabled={busy === r.subject}
                        />
                      )}
                      {r.subject === PUBLIC_SUBJECT ? (
                        // The public holds viewer only, granted after a dry run of its own.
                        <span className="px-2 text-xs capitalize text-text-muted">{roleWord(r.role)}</span>
                      ) : (
                        <div className="w-36 shrink-0">
                          <Select
                            triggerProps={{ "aria-label": `Role for ${subjectLabel(r.subject, org)}` }}
                            value={r.role}
                            disabled={busy === r.subject}
                            onSelect={(value) => {
                              const role = oneOf(roleValues, value);
                              if (role !== null && role !== r.role) onChangeRole(r, role);
                            }}
                            options={roles.map((opt) => ({ value: opt.value, label: opt.label }))}
                          />
                        </div>
                      )}
                      <IconButton
                        icon="trash"
                        type="danger"
                        size="sm"
                        label={removeLabel(r.subject, org)}
                        tooltip={r.subject === "everyone" ? removeLabel(r.subject, org) : `Remove from ${name}`}
                        onClick={() => onRemove(r.subject)}
                        disabled={busy === r.subject}
                      />
                    </>
                  ) : (
                    <>
                      <span className="px-2 text-xs capitalize text-text-muted">{roleWord(r.role)}</span>
                      {manageReason && !namesMe(r, me) && (
                        <Unavailable reason={manageReason}>
                          <ClickIconButton
                            type="danger"
                            size="sm"
                            icon="trash"
                            aria-label={removeLabel(r.subject, org)}
                          />
                        </Unavailable>
                      )}
                    </>
                  )}
                </li>
              ))}
            </ul>
            <MoreButton label={members.moreLabel} onClick={members.showMore} />
          </div>
        )}
        {inherited === null ? (
          <Loading label="Loading who else can see it" />
        ) : (
          inherited.map((p) => <InheritedSection key={p.namespace} access={p} me={me} org={org} />)
        )}
      </div>

      {isCollection && rows !== null && !rows.some((r) => r.subject === PUBLIC_SUBJECT && r.status === "active") && (
        <PublicGrant
          org={org}
          namespace={namespace}
          allowed={publicGrantAllowed(whoami, canManage)}
          onGranted={() => {
            load();
            onChanged?.();
          }}
        />
      )}

      {/* Under the rows and above the add controls, so nothing above it moves when it arrives. */}
      {canManage && (
        <ImportedCopiesNote
          copies={copies}
          who="Anyone you add"
          noun={isCollection ? "collection" : isCode ? "repository" : "namespace"}
          removal
        />
      )}

      {canManage && adding && (
        <div className="mt-4 space-y-2 border-t border-border pt-4">
          <div className="flex items-start gap-2">
            <div className="min-w-0 flex-1">
              <TextField
                aria-label={
                  isCollection
                    ? "Login handle, email, group, agent or everyone to share with"
                    : `Login handle or email of the ${isCode ? "reader" : "member"} to add`
                }
                value={newSubject}
                onChange={(value) => setNewSubject(value)}
                placeholder={isCollection ? "login handle, email, group:, agent: or everyone" : "login handle or email"}
                autoFocus
                onKeyDown={(e) => e.key === "Enter" && onAdd()}
                {...fieldError(ADD_ERROR_ID, err)}
                aria-describedby={err ? `${ADD_ERROR_ID} ${ADD_HELP_ID}` : ADD_HELP_ID}
              />
            </div>
            <div className="w-36 shrink-0">
              <Select
                triggerProps={{ "aria-label": `Role for the new ${isCode ? "reader" : "member"}` }}
                value={newRole}
                onSelect={(value) => {
                  const role = oneOf(roleValues, value);
                  if (role !== null) setNewRole(role);
                }}
                options={roles.map((opt) => ({ value: opt.value, label: opt.label }))}
              />
            </div>
          </div>
          <p className="text-xs text-text-muted">{roles.find((r) => r.value === newRole)?.desc}</p>
          <SubjectHelp id={ADD_HELP_ID} collection={isCollection} />
          <div className="flex items-start gap-2">
            <div className="shrink-0">
              <Label htmlFor={EXPIRES_ID} className="mb-1 block">
                Expires (optional)
              </Label>
              <input
                id={EXPIRES_ID}
                type="date"
                min={tomorrowUtc()}
                value={newExpires}
                aria-describedby={EXPIRES_HELP_ID}
                onChange={(e) => setNewExpires(e.target.value)}
              />
            </div>
            <div className="min-w-0 flex-1">
              <TextField
                label="Reason (optional)"
                value={newReason}
                onChange={(value) => setNewReason(value)}
                maxLength={GRANT_REASON_MAX}
                placeholder="Why this access is given"
              />
            </div>
          </div>
          <p id={EXPIRES_HELP_ID} className="text-xs text-text-muted">
            The access ends at the start of that day in UTC.
          </p>
        </div>
      )}
      {/* Outside the add field, which a grant or Cancel closes: an earlier link stays to copy. */}
      {canManage && <InviteLinks links={sent.filter((x) => x.key === rowsKey)} className="mt-4 space-y-2" />}

      {manageReason && (
        <ModalFooter>
          <Unavailable reason={manageReason}>
            <Button type="primary" htmlType="button" iconLeft="plus">
              {addLabel}
            </Button>
          </Unavailable>
        </ModalFooter>
      )}
      {canManage && (
        <ModalFooter>
          {adding ? (
            <>
              <Button
                type="secondary"
                htmlType="button"
                onClick={() => {
                  setAdding(false);
                  setNewSubject("");
                  setNewExpires("");
                  setNewReason("");
                  setErr(null);
                }}
              >
                Cancel
              </Button>
              <Button
                type="primary"
                htmlType="button"
                iconLeft="plus"
                onClick={onAdd}
                disabled={!newSubject.trim()}
                loading={busy === "__add__"}
              >
                Add
              </Button>
            </>
          ) : (
            <Button type="primary" htmlType="button" iconLeft="plus" onClick={() => setAdding(true)}>
              {addLabel}
            </Button>
          )}
        </ModalFooter>
      )}
    </Modal>
  );
}

/** "Also can see it, through <parent>": the parent's active members, read-only, and its link. */
function InheritedSection({ access, me, org }: { access: InheritedAccess; me: readonly string[]; org: string }) {
  const active = (access.rows ?? []).filter((r) => r.status === "active");
  const heading = `Also can see it, through ${access.title}`;
  const rows = useShowMore(active, MORE_SHOWN, MEMBER_ROWS);
  return (
    <section aria-label={heading} className="mt-4 border-t border-border pt-3">
      <div className="mb-1 text-xs font-medium text-text-muted">
        {"Also can see it, through "}
        {access.onOpen ? (
          // A real link: a modified click opens it in a new tab, a plain one in place.
          <PlaceLink collection={access.namespace} onOpen={access.onOpen}>
            {access.title}
          </PlaceLink>
        ) : (
          access.title
        )}
      </div>
      {access.rows === null ? (
        <p className="py-1 text-sm text-text-muted">{access.note ?? "Its members couldn't be read."}</p>
      ) : active.length === 0 ? (
        <p className="py-1 text-sm text-text-muted">No one is named there.</p>
      ) : (
        <div className="space-y-1">
          {active.length > MORE_SHOWN && (
            <div className="text-xs text-text-muted">{`Members there (${fmtInt(active.length)})`}</div>
          )}
          <ul ref={rows.list} className="space-y-1">
            {rows.shown.map((r) => (
              <li
                key={r.subject}
                data-subject={r.subject}
                tabIndex={-1}
                className="flex items-center gap-3 rounded-lg p-2.5"
              >
                {/* A parent is a collection, whose roles are named as they are. */}
                <RoleIcon role={r.role} word={r.role} />
                <div className="min-w-0 flex-1">
                  <SubjectName r={r} me={me} org={org} />
                </div>
                <span className="px-2 text-xs capitalize text-text-muted">{r.role}</span>
              </li>
            ))}
          </ul>
          <MoreButton label={rows.moreLabel} onClick={rows.showMore} />
        </div>
      )}
      {access.cut && (
        <p className="text-xs text-text-muted">{`Only the first ${fmtInt(GRANTS_READ)} grants there were read.`}</p>
      )}
    </section>
  );
}

/** `role`'s icon, labelled `word`: the role as the namespace names it. */
function RoleIcon({ role, word }: { role: GrantRole; word: string }) {
  const label = word.charAt(0).toUpperCase() + word.slice(1);
  if (role === "admin") return <Icon name="star" size="xs" color="var(--global-color-text-muted)" aria-label={label} />;
  if (role === "writer") return <Icon name="user" size="xs" color="var(--color-text-muted)" aria-label={label} />;
  return <Icon name="eye" size="xs" color="var(--color-text-muted)" aria-label={label} />;
}
