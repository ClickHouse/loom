import type { ReactNode } from "react";
import { Icon } from "@clickhouse/click-ui/Icon";

/** A `<details>`'s summary with Click UI's chevron in place of the browser's marker, turned
 *  while open; its `<details>` takes the `group` class. */
export function Summary({ className = "", children }: { className?: string; children: ReactNode }) {
  return (
    <summary className={`cursor-pointer list-none flex items-center gap-1.5 ${className}`}>
      <Icon name="chevron-right" size="xs" aria-hidden="true" className="transition-transform group-open:rotate-90" />
      {children}
    </summary>
  );
}
