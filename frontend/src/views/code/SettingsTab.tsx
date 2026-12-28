import { useState, type ReactNode } from "react";
import { Table, type TableRowType } from "@clickhouse/click-ui/Table";
import type { CodeId } from "../../api";
import { codeIndexStatus, type CodeRepoSettings, type CodeSettingApplies } from "../../api/code";
import { EmptyState } from "../../components/EmptyState";
import { Loading, SectionHeading } from "../../components/ui";
import { ListState } from "../../components/ui/ListState";
import { useAbortableEffect } from "../../lib/hooks";

// A branch's settings, read only: what its repository entry says, what each setting does and
// how a change to it takes effect. The server says the last; nothing here is edited.

type Field = Exclude<keyof CodeRepoSettings, "applies" | "at_default" | "source">;

interface Row {
  field: Field;
  name: string;
  about: string;
  value: (s: CodeRepoSettings) => ReactNode;
}

const APPLIES: Record<CodeSettingApplies, string> = {
  at_once: "At once",
  next_pass: "At the next indexing pass",
  remove_add: "By removing it and adding it again",
  configuration: "In the deployment's configuration",
  never: "Not configurable here",
};

const code = (text: string) => <span className="font-mono wrap-anywhere">{text}</span>;
const list = (values: string[], none = "None") => (values.length ? code(values.join(", ")) : none);
const yes = (on: boolean) => (on ? "Yes" : "No");

const REPOSITORY: Row[] = [
  {
    field: "remote",
    name: "Git remote",
    about: "Where the code is fetched from.",
    value: (s) => (s.remote ? code(s.remote) : "A path on the server"),
  },
  {
    field: "indexer",
    name: "Indexed by",
    about: "Which Loom instance builds the index.",
    value: (s) => (s.indexer === "external" ? "Another Loom instance" : "This deployment"),
  },
  {
    field: "access_token_stored",
    name: "Access token",
    about: "What Loom presents to a private remote. It is never shown.",
    value: (s) => (s.access_token_stored ? "Stored" : "None"),
  },
  {
    field: "path_prefixes",
    name: "Indexed paths",
    about: "Only files under these paths are indexed.",
    value: (s) => (s.path_prefixes.some(Boolean) ? code(s.path_prefixes.join(", ")) : "Whole repository"),
  },
  {
    field: "exclude",
    name: "Excluded files",
    about: "Files matching these patterns are not indexed.",
    value: (s) => list(s.exclude),
  },
  {
    field: "exclude_generated",
    name: "Skip generated files",
    about: "Leaves out files whose content says they are generated.",
    value: (s) => yes(s.exclude_generated),
  },
  {
    field: "ignore_file",
    name: "Ignore file",
    about: "The repository's own file of patterns that are not indexed.",
    value: (s) => (s.ignore_file ? code(s.ignore_file) : "None"),
  },
  {
    field: "include_contrib",
    name: "Index contrib",
    about: "Whether vendored code in the contrib folder is indexed.",
    value: (s) => yes(s.include_contrib),
  },
  {
    field: "include_contrib_paths",
    name: "Contrib paths indexed anyway",
    about: "Indexed even while the rest of contrib is left out.",
    value: (s) => list(s.include_contrib_paths),
  },
  {
    field: "embed_exclude",
    name: "Not embedded",
    about: "Matching files are indexed but not searched by meaning.",
    value: (s) => list(s.embed_exclude),
  },
  {
    field: "git_extra_branches",
    name: "Extra mirrored branches",
    about: "Further branches the mirror fetches. This index does not include them.",
    value: (s) =>
      s.indexer === "external" ? "No local mirror" : s.git_extra_branches ? code(s.git_extra_branches) : "None",
  },
  {
    field: "git_fetch_pr_heads",
    name: "Pull request heads",
    about: "This entry can request the heads of open pull requests. The deployment must also allow fetching them.",
    value: (s) =>
      s.indexer === "external"
        ? "No local mirror"
        : s.git_fetch_pr_heads
          ? "Enabled for this entry"
          : "Disabled for this entry",
  },
];

const BRANCH: Row[] = [
  { field: "branch", name: "Branch", about: "The branch this index follows.", value: (s) => code(s.branch) },
  {
    field: "trunk",
    name: "Marked as trunk",
    about: "Eligible branches can inherit access from the trunk. main and master count without the mark.",
    value: (s) => yes(s.trunk),
  },
  {
    field: "org_readable",
    name: "Readable by the whole org",
    about: "Every member of the org can read the index.",
    value: (s) => yes(s.org_readable),
  },
  {
    field: "forge",
    name: "Pull requests read from",
    about: "Where merged pull requests come from.",
    value: (s) => (s.forge === "forgejo" ? "Forgejo" : s.forge === "git" ? "Git history" : "Chosen by the host"),
  },
  {
    field: "depends_on",
    name: "Depends on",
    about: "Namespaces searched for a definition that is missing here. Lists only those you can read.",
    value: (s) => list(s.depends_on),
  },
  {
    field: "scip_producer",
    name: "Compiler indexer",
    about: "Gives exact callers and callees for one language.",
    value: (s) => (s.scip_producer ? code(s.scip_producer) : "Chosen from the build files"),
  },
  {
    field: "scip_extra_producers",
    name: "Further compiler indexers",
    about: "Run over the same tree for other languages.",
    value: (s) => list(s.scip_extra_producers),
  },
  {
    field: "scip_ts_projects",
    name: "TypeScript projects",
    about: "Folders indexed when the root is not a TypeScript project.",
    value: (s) => list(s.scip_ts_projects, "Chosen automatically"),
  },
  {
    field: "embed_reuse_from",
    name: "Copies embeddings from",
    about: "Unchanged content takes that namespace's vectors instead of new ones. Named only if you can read it.",
    value: (s) => (s.embed_reuse_from ? code(s.embed_reuse_from) : "None"),
  },
];

const HEADERS = [{ label: "Setting" }, { label: "Value" }, { label: "A change applies" }];

function rows(of: Row[], s: CodeRepoSettings): TableRowType[] {
  return of.map((r) => ({
    id: r.field,
    items: [
      {
        label: (
          <span className="block">
            <span className="block font-medium">{r.name}</span>
            <span className="block text-xs text-text-muted">{r.about}</span>
          </span>
        ),
        overflowMode: "wrap",
      },
      {
        label: (
          <span>
            {r.value(s)}
            {s.applies[r.field] !== "never" && s.at_default.includes(r.field) && (
              <span className="text-text-muted"> (default)</span>
            )}
          </span>
        ),
        overflowMode: "wrap",
      },
      {
        label:
          r.field === "access_token_stored" && s.applies[r.field] === "next_pass"
            ? "At the next fetch"
            : (APPLIES[s.applies[r.field]] ?? ""),
        overflowMode: "wrap",
      },
    ],
  }));
}

export function SettingsTab({ id }: { id: CodeId }) {
  // undefined while the read is out; null when the server answers none.
  const [settings, setSettings] = useState<CodeRepoSettings | null | undefined>(undefined);
  const [error, setError] = useState<unknown>(null);
  const [attempt, retry] = useState(0);

  useAbortableEffect(
    (signal, live) => {
      codeIndexStatus(id, { signal })
        .then((s) => {
          if (live()) setSettings(s?.settings ?? null);
        })
        .catch((e: unknown) => {
          if (live()) setError(e);
        });
    },
    // `id` is a fresh object each parent render; its two fields are the identity.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [id.org, id.namespace, attempt],
  );

  if (error)
    return (
      <ListState
        kind="error"
        things="settings"
        error={error}
        onRetry={() => {
          setError(null);
          retry((n) => n + 1);
        }}
      />
    );
  if (settings === undefined) return <Loading label="Loading the settings" />;
  if (settings === null)
    return (
      <EmptyState
        icon="gear"
        title="No settings to show"
        description="This server answers no settings for this namespace."
      />
    );
  return (
    <div className="space-y-6">
      <p className="text-sm text-text-muted">
        {settings.source === "config"
          ? "Read-only. This entry is defined in the deployment's configuration."
          : "Read-only. This entry was added from the dashboard or the API."}
      </p>
      {(
        [
          ["Repository", REPOSITORY],
          ["This branch", BRANCH],
        ] as const
      ).map(([title, of]) => (
        <section key={title}>
          <SectionHeading label={title} level={2} />
          <Table aria-label={`${title} settings`} size="sm" headers={HEADERS} rows={rows(of, settings)} />
        </section>
      ))}
    </div>
  );
}
