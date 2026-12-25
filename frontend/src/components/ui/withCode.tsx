import type { ReactNode } from "react";

/** A sentence whose names stand in backticks: those spans as code, the rest as text. */
export function withCode(text: string): ReactNode[] {
  return text.split("`").map((part, i) =>
    i % 2 === 1 ? (
      <code key={i} className="font-mono">
        {part}
      </code>
    ) : (
      part
    ),
  );
}
