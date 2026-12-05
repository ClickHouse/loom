/**
 * Where an added document source's copies go, chosen in the Library's add dialog: the place
 * the dialog opened from, or a collection the person writes. Loaded with the dialog.
 *
 * It owns the pick and its two reads: who can see the pick, which is the Library header's
 * read (`useAudience`, over its grants and each parent's), and whether the pick takes
 * sources. The dialog gets one `destination` and sends every call to it. Nothing here
 * authorizes: the server authorizes each call on the place it names.
 */
import { type CSSProperties, useEffect, useId, useMemo, useState } from "react";
import { Select } from "@clickhouse/click-ui/Select";
import type { CollectionEntry } from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { CollectionsListNote } from "../components/ui/CollectionsListNote";
import { AddSourceDialog, type AudienceConfirmed, type SourceDestination } from "../flows/KnowledgeSourceDialog";
import { collectionsListState, distinctTitle, namespaceLabel } from "../lib/collections";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { mySpellings, namesMe } from "../lib/grantSubject";
import { useAbortableEffect } from "../lib/hooks";
import type { PlaceNoun } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";
import { type ReadAt, SIGN_IN_OFF, useAudience } from "./CollectionSharing";
import { type ReadableCollections, treeOrder } from "./LibraryCollections";

/** The Library's collections, as the destination field lists them. */
export interface SourceDestinations {
  /** The Library's whole-list read: its last answer and its failure. */
  collections: Pick<ReadableCollections, "kept" | "error">;
  /** Titles two collections share (`repeatedTitles`): those show their address too. */
  repeated: Set<string>;
  /** Every collection the person can read, by name. */
  byName: Map<string, CollectionEntry>;
  /** Show a collection in the Library. */
  onOpenPlace: (collection: string) => void;
}

/** What two reads of an audience are compared by: per collection of the way up, its name and
 *  the sorted subjects of its active grants, with the cut and failed marks, then the parent
 *  the list leaves out. Roles are left out: they do not change who can see. */
export function audienceStamp(grants: ReadAt[], above: string | null): string {
  return JSON.stringify([
    grants.map((g) => [
      g.namespace,
      g.rows
        .filter((r) => r.status === "active")
        .map((r) => r.subject)
        .sort(),
      !!g.cut,
      !!g.failed,
    ]),
    above,
  ]);
}

/** Whether the place picked takes a new source: read once per pick, from its source list. */
type Takes = { namespace: string; answer: "yes" | "no" | { error: unknown } };

export function AddSourceToDestination({
  org,
  opened,
  admin,
  destinations,
  onOpenChange,
  onAdded,
}: {
  org: string;
  /** The place the dialog opened from: offered first, whatever the list's state. */
  opened: { namespace: string; label: string; noun: PlaceNoun };
  /** The caller administers the place it opened from. */
  admin: boolean;
  destinations: SourceDestinations;
  onOpenChange: (open: boolean) => void;
  onAdded: (name: string, to: { namespace: string; title: string }) => void;
}) {
  const subject = useStore((s) => s.whoami?.subject ?? "");
  const { collections, repeated, byName } = destinations;
  const rows = collections.kept?.rows ?? null;
  // Null once the pick left the Library's list while the dialog was open.
  const [pick, setPick] = useState<string | null>(opened.namespace);
  const selectId = useId();
  const describedBy = useId();

  const openedCollection = opened.noun === "collection" ? (byName.get(opened.namespace) ?? null) : null;
  const openedTitle = openedCollection ? distinctTitle(openedCollection, repeated) : opened.label;
  // The opening place once, then every collection the person writes that is not a person's own.
  const options = useMemo(
    () => [
      {
        namespace: opened.namespace,
        label: opened.noun === "namespace" ? namespaceLabel(opened.namespace) : openedTitle,
        depth: 0,
      },
      ...treeOrder(rows ?? [])
        .filter(({ c }) => !c.personal && c.role !== "viewer" && c.namespace !== opened.namespace)
        .map(({ c, depth }) => ({ namespace: c.namespace, label: distinctTitle(c, repeated), depth })),
    ],
    [rows, repeated, opened.namespace, opened.noun, openedTitle],
  );
  useEffect(() => {
    // Deleted, or the person's role there revoked: no call may name it any more.
    if (rows === null || pick === null || pick === opened.namespace) return;
    if (options.some((o) => o.namespace === pick)) return;
    setPick(null);
  }, [rows, pick, options, opened.namespace]);

  const elsewhere = pick !== null && pick !== opened.namespace ? pick : null;
  // Anything but the opening place when that is a namespace is a collection, whose audience
  // is read from the grants of the collection that exists.
  const isCollection = pick !== null && (elsewhere !== null || opened.noun === "collection");
  const collection = isCollection && pick !== null ? (byName.get(pick) ?? null) : null;
  const title = collection ? distinctTitle(collection, repeated) : pick === opened.namespace ? openedTitle : "";
  const audience = useAudience({
    org,
    collection,
    byName,
    repeated,
    truncated: collections.kept?.truncated ?? false,
    // Retry stays in the dialog: the focus goes back to the select the line describes.
    retryFocus: () => document.getElementById(selectId)?.focus(),
  });

  const [takes, setTakes] = useState<Takes | null>(null);
  useAbortableEffect(
    async (signal, live) => {
      if (!elsewhere) return;
      try {
        const r = await listKnowledgeSources({ org, namespace: elsewhere }, { signal });
        if (live()) setTakes({ namespace: elsewhere, answer: r.accepts_sources !== false ? "yes" : "no" });
      } catch (error) {
        if (live()) setTakes({ namespace: elsewhere, answer: { error } });
      }
    },
    [org, elsewhere],
  );
  // The opening place offered Add, so it takes sources.
  const taking = elsewhere === null ? "yes" : takes?.namespace === elsewhere ? takes.answer : "reading";

  // Who can see the pick, in the review's words, and what a check of it answers for. A
  // collection the list does not hold, or whose grants are unread, has neither.
  let who = "";
  let stamp = "";
  if (pick !== null && !isCollection) {
    who = `Whoever reads the namespace ${pick} reads what it imports.`;
    stamp = `namespace ${pick}`;
  } else if (collection && audience.signInOff) {
    who = `Who can see it: ${SIGN_IN_OFF.who} · ${SIGN_IN_OFF.how}`;
    stamp = "sign-in off";
  } else if (collection && audience.grants && audience.words) {
    who = `Who can see it: ${[audience.words.who, audience.words.how].filter(Boolean).join(" · ")}`;
    stamp = audienceStamp(audience.grants, audience.above);
  }

  // A connected account's owner needs a grant in their own name on the place itself. Said
  // only when its grants were read whole and none names the person as writer or admin.
  const own = collection && !audience.signInOff ? audience.grants?.[0] : undefined;
  const mine = mySpellings(subject, audience.grants?.flatMap((g) => g.rows) ?? []);
  const named =
    !own ||
    own.cut ||
    !subject ||
    own.rows.some((r) => r.status === "active" && r.role !== "viewer" && namesMe(r, mine));
  const hint = named
    ? ""
    : `${title} gives you access through a group or a collection above it. A connected account needs a grant in your own name: ask an admin of ${title} to add you as a writer, or use a collection you created.`;

  // Add runs only on a check that answered for `stamp`: the check's fingerprint holds it.
  const confirm = async (): Promise<AudienceConfirmed> => {
    // A namespace reads no grants, and with sign-in off they decide nothing.
    if (!collection || audience.signInOff) return { kind: "same" };
    try {
      const grants = await audience.again();
      if (audienceStamp(grants, audience.above) === stamp) return { kind: "same" };
      // A parent whose grants the check read and this read could not: a failed read, not
      // another audience. One the check already found unread is part of its stamp.
      const unread = grants.find(
        (g) => g.failed && !audience.grants?.some((was) => was.failed && was.namespace === g.namespace),
      );
      if (!unread) return { kind: "changed" };
      const parent = `${audience.titleOf(unread.namespace)}, a collection above ${title}`;
      return {
        kind: "failed",
        words: unread.refused
          ? `Nothing was added. Who can see ${parent}, isn't shown to you: check again.`
          : `Nothing was added. Couldn't read who can see ${parent}: check again.`,
      };
    } catch (e) {
      const refused = e instanceof ApiError && e.status === 403;
      const what = refused ? `Who can see ${title} isn't shown to you` : `Couldn't read who can see ${title}`;
      return { kind: "failed", words: `Nothing was added. ${what}: ${errorLine(e, { read: true })}` };
    }
  };

  const field = (
    <div className="space-y-1.5">
      <Select
        id={selectId}
        label="Destination"
        value={pick ?? ""}
        placeholder="Pick a place"
        onSelect={setPick}
        triggerProps={{ "aria-describedby": describedBy }}
        showSearch
      >
        {options.map((o) => (
          <Select.Item key={o.namespace} value={o.namespace}>
            <span className="collection-depth" style={{ "--depth": o.depth } as CSSProperties}>
              {o.label}
            </span>
          </Select.Item>
        ))}
      </Select>
      {/* The select's description: who can see the pick, and whether it takes a source. */}
      <div
        id={describedBy}
        role="status"
        aria-busy={audience.reading || taking === "reading" || undefined}
        className="space-y-1 text-sm text-text-muted"
      >
        {pick !== null && !isCollection && <p>{who}</p>}
        {collection && <div className="flex">{audience.line}</div>}
        {taking === "no" && <p>This collection takes no new document sources.</p>}
        {typeof taking === "object" && (
          <p>{`Couldn't read whether ${title} takes document sources: ${errorLine(taking.error, { read: true })}`}</p>
        )}
        {pick === null && <p>That collection is no longer listed: pick another.</p>}
      </div>
      <CollectionsListNote state={collectionsListState(collections)} />
    </div>
  );

  const destination: SourceDestination = {
    field,
    namespace: pick,
    title,
    noun: isCollection ? "collection" : opened.noun,
    who,
    stamp,
    ready: who !== "" && taking === "yes",
    admin: pick === opened.namespace ? admin : collection?.role === "admin",
    hint,
    confirm,
  };
  return (
    <AddSourceDialog
      open
      org={org}
      namespace={opened.namespace}
      label={opened.label}
      noun={opened.noun}
      destination={destination}
      onOpenChange={onOpenChange}
      onAdded={(name, to) => {
        if (to) onAdded(name, to);
      }}
    />
  );
}
