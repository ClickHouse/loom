// The Draft cases of a regression suite: the cases agents filed for it that no revision
// holds. Add to suite makes a draft an unpublished added case, which goes out with
// Publish under the draft's id; Dismiss removes it for good.
import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Table } from "@clickhouse/click-ui/Table";
import { dismissDrafts, type SuiteDraft } from "../../api/suites";
import { NameBadge } from "../../components/AgentBadge";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast, toastError } from "../../components/Toast";
import { ListTime, SectionHeading } from "../../components/ui";
import { RowMenu } from "../../components/ui/RowMenu";
import { useIdentity } from "../../lib/state";
import { kindLabel } from "../../lib/suiteCaseWords";
import { originLists } from "./SuiteCaseForm";

const HEADERS = [
  { label: "Prompt" },
  { label: "Kind", width: "150px" },
  { label: "Drafted", width: "170px" },
  { label: <span className="sr-only">Actions</span>, width: "190px" },
];

export function SuiteDrafts({
  suite,
  drafts,
  onAdd,
  onDismissed,
}: {
  suite: string;
  /** The suite's pending drafts that are not among the unpublished changes. */
  drafts: SuiteDraft[];
  /** The draft becomes an unpublished added case. */
  onAdd: (draft: SuiteDraft) => void;
  /** The server no longer holds the draft as pending. */
  onDismissed: (caseId: string) => void;
}) {
  const identity = useIdentity();
  const heading = useId();
  const [busy, setBusy] = useState(false);

  const dismiss = async (draft: SuiteDraft) => {
    const ok = await confirmAction({
      title: "Dismiss this draft case?",
      message: "A dismissed draft cannot be restored.",
      confirmLabel: "Dismiss",
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      const answer = await dismissDrafts(identity, suite, [draft.case_id]);
      // None dismissed: someone added it to the suite or dismissed it since the page read.
      if (answer.dismissed > 0) toast("Draft case dismissed");
      else toast("This draft case was already added or dismissed.", "info");
      onDismissed(draft.case_id);
    } catch (e) {
      toastError("Couldn't dismiss the draft case", e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section aria-labelledby={heading}>
      <SectionHeading id={heading} level={2} label="Draft cases" count={drafts.length} />
      {drafts.length === 0 ? (
        <p className="m-0 text-sm text-text-muted">Agents file cases here for a maintainer to take.</p>
      ) : (
        <Table
          aria-label="Draft cases"
          size="sm"
          headers={HEADERS}
          rows={drafts.map((draft) => ({
            id: draft.case_id,
            items: [
              {
                label: (
                  <div className="min-w-0">
                    <p className="m-0 line-clamp-2 whitespace-pre-wrap wrap-anywhere">{draft.case.prompt}</p>
                    {originLists(draft.case.origin).map(([label, entries]) => (
                      <ul key={label} aria-label={label} className="m-0 list-none p-0 text-xs text-text-muted">
                        {entries.map((entry) => (
                          <li key={entry} className="break-all font-mono">
                            {entry}
                          </li>
                        ))}
                      </ul>
                    ))}
                  </div>
                ),
                overflowMode: "wrap" as const,
              },
              { label: kindLabel(draft.case.kind) },
              {
                label: (
                  <div className="min-w-0">
                    <ListTime time={draft.drafted_at} quiet />
                    {draft.drafted_by && (
                      <div className="flex min-w-0">
                        <NameBadge name={draft.drafted_by} quiet />
                      </div>
                    )}
                  </div>
                ),
                overflowMode: "wrap" as const,
              },
              {
                label: (
                  <div className="flex items-center justify-end gap-1">
                    <Button
                      type="secondary"
                      htmlType="button"
                      aria-label={`Add to suite: ${draft.case_id}`}
                      onClick={() => onAdd(draft)}
                    >
                      Add to suite
                    </Button>
                    <RowMenu
                      name={draft.case_id}
                      items={[{ label: "Dismiss…", danger: true, disabled: busy, onSelect: () => void dismiss(draft) }]}
                    />
                  </div>
                ),
              },
            ],
          }))}
        />
      )}
    </section>
  );
}
