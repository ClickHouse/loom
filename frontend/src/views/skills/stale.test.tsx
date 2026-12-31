import { cleanup, render, screen } from "../../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { StaleBadges, StaleMeanings, staleLabel } from "./stale";

// The labels of the stale codes `skill.usage` answers: a short label on the skill, and the
// server's sentence for the code followed by what to do about it.

afterEach(cleanup);

const CHANGED = "The original skill now serves another revision.";
const GONE = "The original skill is no longer published.";

describe("stale labels", () => {
  it("labels the two fork codes and says what to do", () => {
    render(
      <>
        <StaleBadges codes={["fork_original_changed", "fork_original_gone"]} />
        <StaleMeanings codes={["fork_original_changed", "fork_original_gone"]} />
      </>,
    );

    expect(screen.getByText("Original changed")).toBeInTheDocument();
    expect(screen.getByText("Original gone")).toBeInTheDocument();
    expect(
      screen.getByText(
        `Original changed: ${CHANGED} Copy it again to take the new text, or keep this skill as the namespace's own.`,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(`Original gone: ${GONE} This skill stays as the namespace's own.`)).toBeInTheDocument();
  });

  it("says in the server's sentence that a draft's evidence is gone", () => {
    render(
      <>
        <StaleBadges codes={["draft_evidence_gone"]} />
        <StaleMeanings codes={["draft_evidence_gone"]} />
      </>,
    );

    expect(screen.getByText("Draft evidence gone")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Draft evidence gone: A draft names evidence that no longer exists, so it cannot be published. Save it again without that evidence.",
      ),
    ).toBeInTheDocument();
  });

  it("says in the server's sentence that a published revision's evidence changed", () => {
    render(
      <>
        <StaleBadges codes={["published_evidence_changed"]} />
        <StaleMeanings codes={["published_evidence_changed"]} />
      </>,
    );

    expect(screen.getByText("Published evidence changed")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Published evidence changed: The published revision cites evidence that has changed or is gone. Revise or archive this skill.",
      ),
    ).toBeInTheDocument();
  });

  it("shows a code it has no words for by its name", () => {
    expect(staleLabel("review_overdue")).toEqual({ label: "Review overdue" });

    const { container } = render(
      <>
        <StaleBadges codes={["review_overdue"]} />
        <StaleMeanings codes={["review_overdue"]} />
      </>,
    );

    expect(screen.getByText("Review overdue")).toBeInTheDocument();
    // No meaning is written for a code this build does not know.
    expect(container.querySelectorAll("p")).toHaveLength(0);
  });
});
