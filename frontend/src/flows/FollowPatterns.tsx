/**
 * A Slack follow item's channel-name patterns: an Include and an Exclude list, one pattern
 * a line. The form that holds them names, with its other problems, each line the server
 * would refuse (followPatternProblems), before anything is sent.
 */
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { MAX_FOLLOW_GLOBS } from "../lib/knowledgeSources";

/** Under the lists: how a pattern matches. */
export const FOLLOW_PATTERNS_HELP = `One channel-name pattern a line, up to ${MAX_FOLLOW_GLOBS} in each list: * matches any run of characters, ? one. A channel is followed when an Include pattern matches its name (any name while Include is empty) and no Exclude pattern does.`;
/** Under a propose item's lists: how a pattern matches, and that Include names one. */
export const PROPOSE_PATTERNS_HELP = `One channel-name pattern a line, up to ${MAX_FOLLOW_GLOBS} in each list: * matches any run of characters, ? one. A public channel is proposed when an Include pattern matches its name and no Exclude pattern does; Include names at least one.`;
/** The lists' labels of a propose item, apart from a follow item's on the same form. */
export const PROPOSE_LABELS = { include: "Names to propose", exclude: "Names never to propose" };

export function FollowPatterns({
  idPrefix,
  include,
  exclude,
  onInclude,
  onExclude,
  labels = { include: "Include", exclude: "Exclude" },
  help = FOLLOW_PATTERNS_HELP,
}: {
  /** Prefixes the fields' ids, so two forms on a page keep theirs apart. */
  idPrefix: string;
  include: string;
  exclude: string;
  onInclude: (text: string) => void;
  onExclude: (text: string) => void;
  /** The lists' labels: a propose item's differ from a follow item's. */
  labels?: { include: string; exclude: string };
  help?: string;
}) {
  const helpId = `${idPrefix}-follow-help`;
  return (
    <div className="space-y-2">
      <div className="grid gap-2 sm:grid-cols-2">
        <TextAreaField
          id={`${idPrefix}-follow-include`}
          label={labels.include}
          rows={3}
          className="font-mono"
          placeholder="eng-*"
          value={include}
          onChange={onInclude}
          aria-describedby={helpId}
        />
        <TextAreaField
          id={`${idPrefix}-follow-exclude`}
          label={labels.exclude}
          rows={3}
          className="font-mono"
          placeholder="eng-social"
          value={exclude}
          onChange={onExclude}
          aria-describedby={helpId}
        />
      </div>
      <p id={helpId} className="text-xs text-text-muted">
        {help}
      </p>
    </div>
  );
}
