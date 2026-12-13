import { useEffect, useId, useState } from "react";
import { Select } from "@clickhouse/click-ui/Select";
import { Switch } from "@clickhouse/click-ui/Switch";
import type { CodeRepoSummary, DocumentRulesOut, RegisterResult } from "../../api";
import { docsText } from "../../lib/docsText";
import { notApplied } from "../../lib/notApplied";
import { sharedCodeRepos } from "../../lib/sharedReads";
import { Alert } from "../ui";

/** One field of the namespace's document rules, as `namespace.register` takes it. */
export type DocumentRulesPatch = { document_repo: string } | { document_auto_anchors: boolean };

export interface NamespaceAnchorSettingsProps {
  org: string;
  /** The rules `namespace.get` served; absent from a server without them, which shows none. */
  rules: DocumentRulesOut | null | undefined;
  locked: boolean;
  /** Why the fields are locked, for a caller who cannot manage the namespace. */
  lockedReason: string | null;
  /** Saves the one changed field; null when the save failed and the caller said so. */
  save: (patch: DocumentRulesPatch) => Promise<RegisterResult | null>;
}

/** The Select's value for no repository: a Select takes no empty value, and a repository's
 *  key always holds a slash. */
const NONE = "none";

/** The value a repository is chosen by: its key with its host, else its name. */
const repoValue = (r: CodeRepoSummary) => r.repo_key || r.repo;

/** The repositories the caller reads, one per repository (a branch row each). */
function readableRepos(rows: readonly CodeRepoSummary[]): CodeRepoSummary[] {
  const seen = new Map<string, CodeRepoSummary>();
  for (const r of rows) if (r.readable !== false && !seen.has(repoValue(r))) seen.set(repoValue(r), r);
  return [...seen.values()].sort((a, b) => a.repo.localeCompare(b.repo));
}

/** The listed repository the rules name: by the reference written, else by its name. */
function chosenRepo(rules: DocumentRulesOut, repos: readonly CodeRepoSummary[]): CodeRepoSummary | null {
  if (!rules.document_repo) return null;
  return (
    repos.find((r) => r.repo_key && r.repo_key === rules.document_repo_ref) ??
    repos.find((r) => r.repo === rules.document_repo_name) ??
    null
  );
}

/**
 * A namespace's rules for its documents' anchors: Automatic anchors, and the repository
 * its documents describe when they name none, with that repository's exclusions read-only.
 * Each change saves the one field; a server a release behind that ignores it says so
 * (FR-81) rather than reading as saved.
 */
export function NamespaceAnchorSettings({ org, rules, locked, lockedReason, save }: NamespaceAnchorSettingsProps) {
  const id = useId();
  const [repos, setRepos] = useState<CodeRepoSummary[]>([]);
  const [ignored, setIgnored] = useState("");
  // The repositories are read only from a server that serves the rules.
  const served = !!rules;
  useEffect(() => {
    if (!served) return;
    let live = true;
    sharedCodeRepos(org)
      .then((rows) => live && setRepos(readableRepos(rows)))
      .catch(() => live && setRepos([]));
    return () => {
      live = false;
    };
  }, [org, served]);
  if (!rules) return null;
  const chosen = chosenRepo(rules, repos);
  const exclusions = chosen?.documents?.auto_anchor_exclude ?? [];
  const send = async (patch: DocumentRulesPatch) => {
    const answer = await save(patch);
    const field = answer ? notApplied(answer, Object.keys(patch))[0] : undefined;
    setIgnored(field ?? "");
  };
  // A repository named but not listed (the caller cannot read it) keeps its reference.
  const current = chosen ? repoValue(chosen) : rules.document_repo ? rules.document_repo_ref || NONE : NONE;
  const options = [
    { value: NONE, label: docsText("ui.settings.none") },
    ...repos.map((r) => ({ value: repoValue(r), label: r.repo })),
    ...(current !== NONE && !chosen ? [{ value: current, label: rules.document_repo_name || current }] : []),
  ];
  return (
    <section aria-labelledby={`${id}-title`} className="space-y-3 border-t border-border pt-4">
      <h3 id={`${id}-title`} className="m-0 text-xs font-medium text-text">
        {docsText("ui.settings.group")}
      </h3>
      {locked && lockedReason && <p className="m-0 text-xs text-text-muted">{lockedReason}</p>}
      <div>
        <Switch
          checked={rules.document_auto_anchors}
          onCheckedChange={(on) => void send({ document_auto_anchors: on === true })}
          disabled={locked}
          aria-describedby={`${id}-auto`}
          label={docsText("ui.settings.auto_anchors")}
          orientation="horizontal"
          dir="start"
        />
        <p id={`${id}-auto`} className="mt-0.5 text-xs text-text-muted">
          {docsText("ui.settings.auto_anchors_hint")}
        </p>
      </div>
      <Select
        label={docsText("ui.settings.document_repo")}
        value={current}
        disabled={locked}
        onSelect={(v) => {
          if (v !== current) void send({ document_repo: v === NONE ? "" : v });
        }}
        options={options}
      />
      {exclusions.length > 0 && (
        <div className="text-xs text-text-muted">
          <p className="m-0">{docsText("ui.settings.exclusions")}</p>
          <ul className="m-0 list-none p-0 font-mono">
            {exclusions.map((g) => (
              <li key={g}>{g}</li>
            ))}
          </ul>
        </div>
      )}
      {ignored && <Alert role="alert" state="warning" text={docsText("ui.not_supported_write", { field: ignored })} />}
    </section>
  );
}
