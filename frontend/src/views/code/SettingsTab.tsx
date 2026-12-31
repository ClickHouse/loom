import { useEffect, useState, type ReactNode } from "react";
import { Table, type TableRowType } from "@clickhouse/click-ui/Table";
import type { CodeId } from "../../api";
import { codeIndexStatus, type CodeRepoSettings, type CodeSettingApplies } from "../../api/code";
import { EmptyState } from "../../components/EmptyState";
import { toast } from "../../components/Toast";
import { Loading, SectionHeading } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { ListState } from "../../components/ui/ListState";
import { useAbortableEffect } from "../../lib/hooks";
import { type Editable, RepositorySettingEditor } from "./RepositorySettingEditor";

type Field = Exclude<keyof CodeRepoSettings, "applies" | "at_default" | "source">;

interface Row {
  field: Field;
  name: string;
  about: string;
  value: (s: CodeRepoSettings) => ReactNode;
}

const APPLIES: Record<CodeSettingApplies, string> = {
  at_once: "Live · At once",
  next_pass: "Live · At the next indexing pass",
  remove_add: "By removing it and adding it again",
  configuration: "Restart required after editing the deployment configuration",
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
    about: "Whether this entry grants the whole org read access. Other grants and inherited access also apply.",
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
    field: "scip_excluded_producers",
    name: "Compiler indexers left out",
    about: "A build file alone does not start these. One named above runs all the same.",
    value: (s) => list(s.scip_excluded_producers ?? []),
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

function timing(field: Field, s: CodeRepoSettings): string {
  if (field === "access_token_stored" && s.applies[field] === "next_pass") return "Live · At the next fetch";
  // Only an operator's entry names these; a branch takes them with the index it is added from.
  if (field === "scip_excluded_producers" && s.applies[field] === "never")
    return s.scip_excluded_producers?.length
      ? "Inherited from the index it was added from"
      : "Set only in an operator's entry";
  return APPLIES[s.applies[field]] ?? "";
}

type EditableRow = Row & { field: Editable };

function editable(row: Row, s: CodeRepoSettings, orgAdmin: boolean): row is EditableRow {
  if (s.source !== "registry" || !["at_once", "next_pass"].includes(s.applies[row.field])) return false;
  switch (row.field) {
    case "org_readable":
      return orgAdmin;
    case "access_token_stored":
      return s.remote.startsWith("https://");
    case "depends_on":
    case "forge":
      return true;
    default:
      return false;
  }
}

function rows(
  of: Row[],
  s: CodeRepoSettings,
  orgAdmin: boolean,
  refreshing: boolean,
  edit?: (row: EditableRow) => void,
): TableRowType[] {
  // During an upgrade an older replica answers without the fields it does not know.
  const answered = of.filter((r) => s[r.field] !== undefined);
  return answered.map((r) => ({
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
        label: (
          <div className="flex items-center gap-2 flex-wrap justify-between">
            <span>{timing(r.field, s)}</span>
            {edit && editable(r, s, orgAdmin) && (
              <BusyButton
                busy={refreshing}
                type="secondary"
                htmlType="button"
                aria-label={`Change ${r.name}`}
                onClick={() => edit(r)}
              >
                Change
              </BusyButton>
            )}
          </div>
        ),
        overflowMode: "wrap",
      },
    ],
  }));
}

export interface PendingSettings {
  deadline: number;
  orgReadable?: boolean;
}

export function SettingsTab({
  id,
  canEdit = false,
  orgAdmin = false,
  initialRefreshAt = null,
  onChanged,
}: {
  id: CodeId;
  canEdit?: boolean;
  orgAdmin?: boolean;
  initialRefreshAt?: number | null;
  onChanged?: (change: PendingSettings) => void;
}) {
  const [editing, edit] = useState<EditableRow | null>(null);
  // undefined while the read is out; null when the server answers none.
  const [settings, setSettings] = useState<CodeRepoSettings | null | undefined>(undefined);
  const [error, setError] = useState<unknown>(null);
  const [attempt, retry] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshAt, setRefreshAt] = useState(initialRefreshAt);

  // The first read after saving can hit a replica that still has the old entry.
  // Read once more after the refresh interval, without disturbing an open editor.
  useEffect(() => {
    if (refreshAt === null || editing) return;
    const timer = window.setTimeout(
      () => {
        setRefreshAt(null);
        setRefreshing(true);
        retry((n) => n + 1);
      },
      Math.max(0, refreshAt - Date.now()),
    );
    return () => window.clearTimeout(timer);
  }, [refreshAt, editing]);

  useAbortableEffect(
    (signal, live) => {
      setError(null);
      codeIndexStatus(id, { signal })
        .then((s) => {
          if (!live()) return;
          setRefreshing(false);
          setSettings(s?.settings ?? null);
        })
        .catch((e: unknown) => {
          if (!live()) return;
          setSettings(undefined);
          setRefreshing(false);
          setError(e);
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
  const writable = canEdit && settings.source === "registry";
  return (
    <div className="space-y-6">
      <p className="text-sm text-text-muted">
        {settings.source === "config"
          ? "Read-only. This entry is defined in the deployment's configuration."
          : writable
            ? "Edits are saved on this branch’s entry. Live changes need no restart."
            : "Read-only. This entry was added from the dashboard or the API."}
      </p>
      {(refreshing || refreshAt !== null) && (
        <p role="status" className="text-sm text-text-muted">
          {refreshing
            ? "Refreshing settings…"
            : "Saved. Values may still show the previous entry until the replicas refresh."}
        </p>
      )}
      {(
        [
          ["Repository", REPOSITORY],
          ["This branch", BRANCH],
        ] as const
      ).map(([title, of]) => (
        <section key={title}>
          <SectionHeading label={title} level={2} />
          <Table
            aria-label={`${title} settings`}
            size="sm"
            headers={HEADERS}
            rows={rows(of, settings, orgAdmin, refreshing, writable ? edit : undefined)}
          />
        </section>
      ))}
      {writable && editing && editable(editing, settings, orgAdmin) && (
        <RepositorySettingEditor
          id={id}
          settings={settings}
          field={editing.field}
          name={editing.name}
          timing={timing(editing.field, settings)}
          onClose={() => edit(null)}
          onSaved={({ refresh_pending, effective_within_s }) => {
            toast(
              `${editing.name} saved for ${id.namespace}. ${refresh_pending ? "Refresh pending. " : ""}Replicas pick up the change within ${effective_within_s} seconds.`,
            );
            edit(null);
            const deadline = Date.now() + effective_within_s * 1000;
            setRefreshAt(deadline);
            setRefreshing(true);
            retry((n) => n + 1);
            onChanged?.({
              deadline,
              orgReadable: editing.field === "org_readable" ? !settings.org_readable : undefined,
            });
          }}
        />
      )}
    </div>
  );
}
