import type { ReadCoverage } from "../../api/knowledge";

/** The server's sentence for what a read left out, word for word, when the read is not
 *  complete (a source behind, a count withheld); nothing for a complete read or one with no
 *  block. Whether it is complete is the server's call, never worked out here. */
export function CoverageNote({ coverage, className = "" }: { coverage?: ReadCoverage | null; className?: string }) {
  if (coverage?.complete !== false || !coverage.summary) return null;
  return (
    <p role="status" className={`text-xs text-text-muted ${className}`}>
      {coverage.summary}
    </p>
  );
}
