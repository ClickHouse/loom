// The Skills page: the skills this server holds, a skill's own page, and a check of a folder
// against the package rules. Every name, description, count and state shown is the server's:
// the page keeps no record of its own.
import { useEffect, useState } from "react";
import { ButtonGroup } from "@clickhouse/click-ui/ButtonGroup";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import { Tabs } from "@clickhouse/click-ui/Tabs";
import { getSkill, listSkills, type SkillDetail, type SkillFileEntry, type SkillRow } from "../api";
import { ScopeBadge } from "../components/ScopeBadge";
import { RowSkeleton } from "../components/Skeleton";
import {
  Alert,
  ExternalLink,
  ListRow,
  Loading,
  LoadingSkeleton,
  PageHeader,
  SectionHeading,
  TabTrigger,
} from "../components/ui";
import { DraftSearch } from "../components/ui/DraftSearch";
import { ListState } from "../components/ui/ListState";
import { ListToolbar, ListToolbarSearch } from "../components/ui/ListToolbar";
import { PageContainer } from "../layout/PageContainer";
import { docsUrl } from "../lib/docsLinks";
import { formatBytesShort } from "../lib/format";
import { useAbortableEffect } from "../lib/hooks";
import { oneOf } from "../lib/oneOf";
import { isOpAbsent } from "../lib/opAbsent";
import { readBackLabel } from "../lib/place";
import { urlParam, useIdentity, useStore } from "../lib/state";
import { PHONE_QUERY, useMedia } from "../lib/useMedia";
import { useRowNav } from "../lib/useRowNav";
import { AnswerText, inline } from "./assistant/AnswerText";
import { CodeBlock } from "./assistant/CodeBlock";
import { CheckFolder } from "./skills/CheckFolder";
import { NotServed } from "./skills/NotServed";

const SEARCH_DEBOUNCE_MS = 250;
/** The longest search the server takes. */
const MAX_SEARCH_CHARS = 128;

/** A skill's address on this page: the holder (`builtin` for one built into the server, else
 *  the namespace), then its name. */
function addressOf(row: SkillRow): string {
  return `${row.kind === "builtin" ? "builtin" : row.namespace}/${row.name}`;
}

/** The name an address gives a built-in skill; null for any other address. */
function builtinName(address: string): string | null {
  const at = address.indexOf("/");
  const name = address.slice(at + 1);
  return at > 0 && address.slice(0, at) === "builtin" && name ? name : null;
}

export function Skills() {
  // The skill whose page is open is the address's (`?skill=`), read on every render: a row
  // opened here, Back and Forward, a reload and a copied link all show the same page.
  const [, setMoves] = useState(0);
  useStore((s) => s.navSeq); // a navigation renders the page again
  useEffect(() => {
    const onPop = () => setMoves((n) => n + 1);
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);
  const address = urlParam("skill");
  return address === null ? <SkillList /> : <SkillPage key={address} address={address} />;
}

/** One answer of the list read, or its failure, with what was asked. */
interface ListRead {
  scope: string;
  key: string;
  skills: SkillRow[];
  total: number | null;
  error: unknown;
}

function SkillList() {
  const identity = useIdentity();
  const navigate = useStore((s) => s.navigate);
  const phone = useMedia(PHONE_QUERY);
  const [query, setQuery] = useState("");
  const [builtinOnly, setBuiltinOnly] = useState(false);
  // Bumped by Clear filters: the search box empties with the filters.
  const [searchBox, setSearchBox] = useState(0);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<ListRead | null>(null);
  const rowNav = useRowNav();

  const scope = `${identity.org}/${identity.namespace}`;
  const key = `${scope}/${builtinOnly}/${query}/${retry}`;
  useAbortableEffect(
    async (signal, live) => {
      const asked = { scope, key };
      try {
        const answer = await listSkills(identity, { kind: builtinOnly ? "builtin" : "all", query, signal });
        if (!live()) return;
        setRead({
          ...asked,
          skills: answer.skills ?? [],
          // A count the server did not send is no count, never zero.
          total: typeof answer.total === "number" ? answer.total : null,
          error: null,
        });
      } catch (e) {
        if (live()) setRead({ ...asked, skills: [], total: null, error: e });
      }
    },
    [identity.org, identity.namespace, builtinOnly, query, retry],
  );

  // Rows of another namespace never show under this one; rows of this one stay, marked
  // busy, while a new search or filter is read.
  const here = read?.scope === scope ? read : null;
  const current = here?.key === key ? here : null;
  const error = current?.error ?? null;
  const shown = error === null && here && here.error === null ? here : null;
  const filtering = builtinOnly || query !== "";
  const clearFilters = () => {
    setQuery("");
    setBuiltinOnly(false);
    setSearchBox((n) => n + 1);
  };

  const header = (action: boolean) => (
    <PageHeader title="Skills" actions={action ? <CheckFolder /> : undefined}>
      <span className="hidden sm:contents">
        <ScopeBadge kind="namespace" value={identity.namespace} />
      </span>
    </PageHeader>
  );
  if (error !== null && isOpAbsent(error)) {
    return (
      <PageContainer>
        {header(false)}
        <NotServed />
      </PageContainer>
    );
  }

  const count =
    current && current.error === null && current.total !== null && current.skills.length > 0
      ? countText(current.skills.length, current.total)
      : undefined;
  const filter = (
    <Checkbox
      label="Built into this server"
      checked={builtinOnly}
      onCheckedChange={(c) => setBuiltinOnly(c === true)}
    />
  );
  const open = (row: SkillRow) => navigate("skills", { query: { skill: addressOf(row) }, back: "Skills" });
  const builtin = shown?.skills.filter((r) => r.kind === "builtin") ?? [];
  const held = shown?.skills.filter((r) => r.kind !== "builtin") ?? [];

  return (
    <PageContainer>
      {header(true)}
      <ListToolbar label="Search and filters" count={count}>
        <ListToolbarSearch>
          <DraftSearch
            key={searchBox}
            onSearch={(text) => setQuery(text.trim())}
            settle={{ debounceMs: SEARCH_DEBOUNCE_MS }}
            placeholder="Search skills by name or description"
            aria-label="Search skills"
            maxLength={MAX_SEARCH_CHARS}
          />
        </ListToolbarSearch>
        {!phone && filter}
      </ListToolbar>
      {/* A phone's toolbar has room for the search only: the filter sits under it. */}
      {phone && <div className="mb-3">{filter}</div>}

      {error !== null && (
        <ListState kind="error" things="skills" error={error} onRetry={() => setRetry((n) => n + 1)} />
      )}
      {/* Also the read in flight after an answer with no rows: there are no rows to mark busy. */}
      {error === null && current === null && (shown === null || shown.skills.length === 0) && (
        <LoadingSkeleton label="Loading skills">
          <div className="space-y-2">
            <RowSkeleton />
            <RowSkeleton />
            <RowSkeleton />
          </div>
        </LoadingSkeleton>
      )}
      {/* Said only of the read of what is asked now: a new filter's read in flight is not it. */}
      {current && current.error === null && current.skills.length === 0 && filtering && (
        <ListState kind="filtered" things="skills" filter={query || undefined} onClear={clearFilters} />
      )}
      {current && current.error === null && current.skills.length === 0 && !filtering && (
        <ListState
          kind="empty"
          icon="puzzle-piece"
          title="No skills yet"
          description="A skill is a folder of instructions an agent loads by its description. The ones this server holds are listed here."
        />
      )}
      {shown && shown.skills.length > 0 && (
        <div ref={rowNav} aria-busy={shown !== current || undefined} className="space-y-4">
          {held.length > 0 && <SkillRows label="Skills" rows={held} onOpen={open} />}
          {builtin.length > 0 && (
            <section aria-labelledby="skills-builtin">
              <SectionHeading id="skills-builtin" level={2} label="Built into this server" />
              <div className="mb-2 text-sm text-text-muted">
                <p className="m-0">
                  These are the skills this server holds. Each one's page says how the server serves it.
                </p>
                {/* On a line of its own: in the sentence, only its colour would tell it from the text. */}
                <div>
                  <ExternalLink href={docsUrl("features/integrations/standalone-skills.md")}>
                    Install them without the plugin
                  </ExternalLink>
                </div>
              </div>
              <SkillRows label="Built into this server" rows={builtin} onOpen={open} />
            </section>
          )}
        </div>
      )}
    </PageContainer>
  );
}

/** The toolbar's count, from the server's total: "3 skills", or "first 50 of 73 skills"
 *  when the page holds fewer rows than match. */
function countText(shown: number, total: number): string {
  const noun = total === 1 ? "skill" : "skills";
  return shown < total
    ? `first ${shown.toLocaleString()} of ${total.toLocaleString()} ${noun}`
    : `${total.toLocaleString()} ${noun}`;
}

function SkillRows({ label, rows, onOpen }: { label: string; rows: SkillRow[]; onOpen: (row: SkillRow) => void }) {
  return (
    <ul aria-label={label} className="space-y-2">
      {rows.map((row) => (
        <li key={addressOf(row)}>
          <ListRow data-focus-key={`skill:${addressOf(row)}`}>
            <div className="flex min-w-0 flex-wrap items-baseline gap-x-2">
              <button
                type="button"
                data-row-open=""
                onClick={() => onOpen(row)}
                className="list-row-open min-w-0 break-all font-mono text-sm text-text"
              >
                {row.name}
              </button>
              <span className="text-xs text-text-muted">
                {row.kind === "builtin" ? "Built into this server" : <span className="font-mono">{row.namespace}</span>}
              </span>
            </div>
            {row.description && <p className="m-0 mt-0.5 line-clamp-2 text-xs text-text-muted">{row.description}</p>}
          </ListRow>
        </li>
      ))}
    </ul>
  );
}

/** One read of a skill, or its failure, with what was asked. */
interface SkillRead {
  key: string;
  detail: SkillDetail | null;
  error: unknown;
}

const SKILL_TABS = ["files"] as const;

function SkillPage({ address }: { address: string }) {
  const identity = useIdentity();
  const navigate = useStore((s) => s.navigate);
  const name = builtinName(address);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<SkillRead | null>(null);
  const [view, setView] = useState<"raw" | "rendered">("raw");

  const key = `${identity.org}/${identity.namespace}/${retry}`;
  useAbortableEffect(
    async (signal, live) => {
      // Only a built-in has a page: any other address is the not-found state, with no read.
      if (name === null) return;
      try {
        const detail = await getSkill(identity, { name, kind: "builtin" }, { signal });
        if (live()) setRead({ key, detail, error: null });
      } catch (e) {
        if (live()) setRead({ key, detail: null, error: e });
      }
    },
    [identity.org, identity.namespace, name, retry],
  );
  const now = read?.key === key ? read : null;
  const detail = now?.detail?.found ? now.detail : null;
  const missing = name === null || (now !== null && now.error === null && detail === null);
  const tab = oneOf(SKILL_TABS, urlParam("tab")) ?? "files";

  // The way back: the entry the row was opened from (its scroll and focus restored), else
  // the list, for a page a link or a reload opened.
  const back = readBackLabel();
  return (
    <PageContainer>
      <div className="mb-2">
        <Link
          component="button"
          type="button"
          size="sm"
          onClick={() => (back ? history.back() : navigate("skills", { query: {} }))}
        >
          <Icon name="arrow-left" size="sm" aria-hidden="true" />
          Back to {back ?? "Skills"}
        </Link>
      </div>
      <PageHeader title={detail ? detail.name : "Skills"} tab={detail ? "Files" : undefined}>
        {detail && <span className="text-xs text-text-muted">Built into this server</span>}
      </PageHeader>
      {/* One state for a skill that is not there and one the caller may not read, and
          nothing of the address in it. */}
      {missing && <Alert role="status" state="info" text="No skill with this name on this server." />}
      {now?.error != null &&
        (isOpAbsent(now.error) ? (
          <NotServed />
        ) : (
          <ListState kind="error" things="this skill" error={now.error} onRetry={() => setRetry((n) => n + 1)} />
        ))}
      {name !== null && now === null && <Loading label="Loading skill" />}
      {detail && (
        <div className="space-y-4">
          {/* The server's own words for how it serves the skill; a name in backticks is code. */}
          {detail.notice && <Alert state="info" text={<span>{inline(detail.notice)}</span>} />}
          {detail.description && <p className="m-0 text-sm wrap-anywhere">{detail.description}</p>}
          <section aria-labelledby="skill-text">
            <SectionHeading id="skill-text" level={2} label="SKILL.md" />
            <div className="mb-2">
              <ButtonGroup
                aria-label="Show the text"
                options={[
                  { value: "raw", label: "Raw" },
                  { value: "rendered", label: "Rendered" },
                ]}
                selected={view}
                onClick={(v) => setView(v === "rendered" ? "rendered" : "raw")}
              />
            </div>
            {/* The rendered view draws emphasis, lists, tables and code as text nodes: a link
                or an image in the skill shows as it is written, and nothing is fetched. */}
            {view === "raw" ? (
              <CodeBlock testId="skill-raw">{detail.content}</CodeBlock>
            ) : (
              <div data-testid="skill-rendered">
                <AnswerText text={detail.content} />
              </div>
            )}
          </section>
          <Tabs value={tab}>
            <Tabs.TriggersList aria-label="Skill sections" className="mb-3">
              <TabTrigger value="files">Files</TabTrigger>
            </Tabs.TriggersList>
            <Tabs.Content value="files">
              <SkillFiles key={key} name={detail.name} files={detail.files ?? []} />
            </Tabs.Content>
          </Tabs>
        </div>
      )}
    </PageContainer>
  );
}

/** One file's read: its text, or the failure. */
interface FileRead {
  path: string;
  text: string | null;
  error: unknown;
}

/** A skill's files beside `SKILL.md`: each one's path and size. Picking one reads that file
 *  alone and shows its text; one file is open at a time. */
function SkillFiles({ name, files }: { name: string; files: SkillFileEntry[] }) {
  const identity = useIdentity();
  const [picked, setPicked] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  const [read, setRead] = useState<FileRead | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      if (picked === null) return;
      try {
        const answer = await getSkill(identity, { name, kind: "builtin" }, { path: picked, signal });
        if (!live()) return;
        // The read answers the one file asked for; a path the skill no longer holds has none.
        const file = answer.found ? (answer.files ?? []).find((f) => f.path === picked) : undefined;
        setRead({ path: picked, text: file ? file.text : null, error: null });
      } catch (e) {
        if (live()) setRead({ path: picked, text: null, error: e });
      }
    },
    [identity.org, identity.namespace, name, picked, retry],
  );
  const now = read?.path === picked ? read : null;

  if (files.length === 0) return <p className="m-0 text-sm text-text-muted">This skill has no other files.</p>;
  return (
    <ul aria-label="Files" className="space-y-2">
      {files.map((f, i) => {
        const open = picked === f.path;
        const panel = `skill-file-${i}`;
        return (
          <li key={f.path}>
            <div className="flex flex-wrap items-center gap-x-3">
              <button
                type="button"
                aria-expanded={open}
                aria-controls={open ? panel : undefined}
                onClick={() => setPicked(open ? null : f.path)}
                className="flex min-w-0 cursor-pointer items-center gap-1 text-left font-mono text-sm text-text underline-offset-2 hover:underline pointer-coarse:min-h-11"
              >
                <Icon
                  name={open ? "chevron-down" : "chevron-right"}
                  size="xs"
                  aria-hidden="true"
                  className="shrink-0"
                />
                <span className="min-w-0 break-all">{f.path}</span>
              </button>
              <span className="text-xs tabular-nums text-text-muted">{formatBytesShort(f.bytes)}</span>
            </div>
            {open && (
              <div id={panel} className="mt-1">
                {now === null && <Loading label="Loading file" layout="inline" />}
                {now?.error != null &&
                  (isOpAbsent(now.error) ? (
                    <NotServed />
                  ) : (
                    <ListState
                      kind="error"
                      things="this file"
                      error={now.error}
                      onRetry={() => {
                        // The failed read is dropped, so the read in flight shows in its place.
                        setRead(null);
                        setRetry((n) => n + 1);
                      }}
                    />
                  ))}
                {now && now.error === null && now.text === null && (
                  <p className="m-0 text-sm text-text-muted">The skill no longer holds this file.</p>
                )}
                {now && now.error === null && now.text !== null && <CodeBlock>{now.text}</CodeBlock>}
              </div>
            )}
          </li>
        );
      })}
    </ul>
  );
}
