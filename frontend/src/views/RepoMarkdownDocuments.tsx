/**
 * A repository's Markdown files as documents, on its card under the attached documents:
 * the option `code.repo.set_documents` stores on the repository's trunk code namespace, and
 * what the last ingest pass that brought the files over left.
 *
 * A maintainer sets the switch, the path globs and the link template, and saves; turning it
 * off asks first, because the pass then retires the documents it wrote. Everyone else who
 * reads the card sees the same state with the switch off-limits. A refusal is shown under
 * the form, which keeps what was typed. A stored save leaves the focus on the switch: Save
 * is disabled on the clean form and cannot hold it. A server that does not serve the op
 * sends no `documents` on its repository rows (the card then renders no section) or answers
 * the save as an absent op, which removes the section.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Switch } from "@clickhouse/click-ui/Switch";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { setCodeRepoDocuments, type CodeRepoDocuments } from "../api";
import { confirmAction } from "../components/ConfirmDialog";
import { toast } from "../components/Toast";
import { Alert, fieldError } from "../components/ui";
import { needsMaintainer } from "../lib/callReason";
import { humanizeError } from "../lib/errorWords";
import { fmtInt } from "../lib/format";
import { isOpAbsent } from "../lib/opAbsent";

const MARKDOWN_DOCUMENTS = "Markdown files as documents";
const OFF_CONFIRM = "The documents made from this repository's files are removed from search.";
// The op's bound on the option's globs.
const MAX_PATHS = 20;

/** The option as the form holds it: the globs one per line. */
interface Option {
  enabled: boolean;
  paths: string;
  link_template: string;
}

/** The option as the op stores it. */
export type StoredOption = Pick<CodeRepoDocuments, "enabled" | "paths" | "link_template">;

const optionOf = (o: StoredOption): Option => ({
  enabled: o.enabled,
  paths: o.paths.join("\n"),
  link_template: o.link_template,
});

const sameForm = (x: Option, y: Option): boolean =>
  x.enabled === y.enabled && x.paths === y.paths && x.link_template === y.link_template;

export function sameOption(a: StoredOption, b: StoredOption): boolean {
  return sameForm(optionOf(a), optionOf(b));
}

/** "1,234 files are documents, at commit 0123456789ab", then the files left out. */
function PassLine({ entry }: { entry: CodeRepoDocuments }) {
  if (!entry.head) return <p className="text-xs text-text-muted">The next ingest pass brings the files over.</p>;
  const count = entry.count === 1 ? "1 file is a document" : `${fmtInt(entry.count)} files are documents`;
  return (
    <p className="text-xs text-text-muted tabular-nums">
      {`${count}, at commit ${entry.head.slice(0, 12)}`}
      {entry.left_out > 0 && (
        <span>{` · ${fmtInt(entry.left_out)} left out: the paths select more files than one repository may hold as documents`}</span>
      )}
    </p>
  );
}

export function RepoMarkdownDocuments({
  org,
  namespace,
  repo,
  entry,
  editable,
  busy,
  onSaved,
}: {
  org: string;
  /** The repository's trunk code namespace, where the option and the documents live. */
  namespace: string;
  repo: string;
  entry: CodeRepoDocuments;
  /** The caller may call `code.repo.set_documents` there. */
  editable: boolean;
  /** Another write of the card is out. */
  busy: boolean;
  /** The option was stored: the op's answer. */
  onSaved: (stored: StoredOption) => void;
}) {
  // The stored option. The repositories listing serves it from a cached status, so after a
  // save the form keeps the op's answer instead of the row, and the card hands the answer
  // back in `entry` while the row says an option a save here replaced.
  const [saved, setSaved] = useState<Option>(() => optionOf(entry));
  const [draft, setDraft] = useState<Option>(saved);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [absent, setAbsent] = useState(false);
  const id = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  // The op stored the option: read after the commit that clears `saving`, which is the one
  // that enables the switch again.
  const justStored = useRef(false);
  useEffect(() => {
    if (saving || !justStored.current) return;
    justStored.current = false;
    // Lost: on nothing, on the body, or still on the disabled Save. A focus the person
    // moved to an enabled control while the save ran stays there.
    const active = document.activeElement;
    if (!active || active === document.body || active.matches(":disabled")) toggle.current?.focus();
  }, [saving]);
  if (absent) return null;

  // The fields show only while the switch is on; off, the stored paths and template stand.
  const fields = draft.enabled ? draft : saved;
  const paths = fields.paths
    .split("\n")
    .map((p) => p.trim())
    .filter(Boolean);
  const link = fields.link_template.trim();
  const tooMany = paths.length > MAX_PATHS ? `At most ${MAX_PATHS} paths; this is ${paths.length}.` : "";
  const dirty = draft.enabled !== saved.enabled || paths.join("\n") !== saved.paths || link !== saved.link_template;
  const off = busy || saving;

  // An untouched form follows the row: the listing serves the option from a cached status,
  // and the page reads the repositories again on a timer and after each write of the card.
  const listed = optionOf(entry);
  if (!dirty && !saving && !sameForm(listed, saved)) {
    setSaved(listed);
    setDraft(listed);
  }

  const save = async () => {
    if (
      saved.enabled &&
      !draft.enabled &&
      !(await confirmAction({
        title: `Turn off Markdown files as documents for ${repo}?`,
        message: OFF_CONFIRM,
        confirmLabel: "Turn off",
        danger: true,
      }))
    )
      return;
    setSaving(true);
    setError("");
    try {
      const out = await setCodeRepoDocuments(org, namespace, {
        enabled: draft.enabled,
        paths,
        link_template: link,
      });
      justStored.current = true;
      const next = optionOf(out);
      setSaved(next);
      setDraft(next);
      toast(
        next.enabled
          ? `The next ingest pass of ${repo} brings its Markdown files over as documents`
          : `The next ingest pass of ${repo} removes the documents made from its files`,
        "ok",
      );
      onSaved({ enabled: out.enabled, paths: out.paths, link_template: out.link_template });
    } catch (e) {
      if (isOpAbsent(e)) setAbsent(true);
      else setError(humanizeError(e));
    } finally {
      setSaving(false);
    }
  };

  return (
    <section
      aria-label={MARKDOWN_DOCUMENTS}
      aria-busy={saving || undefined}
      className="mt-3 space-y-2 border-t border-border pt-3"
    >
      <Switch
        ref={toggle}
        checked={draft.enabled}
        onCheckedChange={(on) => setDraft((d) => ({ ...d, enabled: on === true }))}
        disabled={!editable || off}
        aria-describedby={editable ? undefined : `${id}-why`}
        label={MARKDOWN_DOCUMENTS}
        orientation="horizontal"
        dir="start"
      />
      {!editable && (
        <p id={`${id}-why`} className="text-xs text-text-muted">
          {needsMaintainer(repo)}
        </p>
      )}
      {editable && draft.enabled && (
        <div className="max-w-2xl space-y-2">
          <div>
            <TextAreaField
              id={`${id}-paths`}
              label="Paths"
              rows={3}
              value={draft.paths}
              onChange={(v) => setDraft((d) => ({ ...d, paths: v }))}
              disabled={off}
              placeholder="**/*.md"
              aria-describedby={`${id}-paths-help`}
              {...fieldError(`${id}-paths-error`, tooMany)}
            />
            <p id={`${id}-paths-help`} className="mt-1 text-xs text-text-muted">
              One glob per line, at most {MAX_PATHS}, relative to the repository root; none selects every .md file. Only
              .md and .markdown files become documents.
            </p>
          </div>
          <div>
            <TextField
              id={`${id}-link`}
              label="Link template"
              value={draft.link_template}
              onChange={(v) => setDraft((d) => ({ ...d, link_template: v }))}
              disabled={off}
              placeholder="https://github.com/owner/name/blob/{commit}/{path}"
              aria-describedby={`${id}-link-help`}
            />
            <p id={`${id}-link-help`} className="mt-1 text-xs text-text-muted">
              An https URL. <code>{"{branch}"}</code>, <code>{"{path}"}</code> and <code>{"{commit}"}</code> stand for
              the branch, the file&apos;s path and the commit the file was read at. Empty: the documents carry no link.
            </p>
          </div>
        </div>
      )}
      {!editable && saved.enabled && (
        <p className="text-xs text-text-muted break-words">
          Paths: <span className="font-mono">{entry.paths.join(", ")}</span>
          {entry.link_template && (
            <>
              {" "}
              · link template: <span className="font-mono">{entry.link_template}</span>
            </>
          )}
        </p>
      )}
      {saved.enabled && <PassLine entry={entry} />}
      {error && <Alert role="alert" state="danger" size="small" text={error} />}
      {editable && (
        <Button
          type="secondary"
          htmlType="button"
          loading={saving}
          disabled={off || !dirty || tooMany !== ""}
          onClick={() => void save()}
        >
          Save
        </Button>
      )}
    </section>
  );
}
