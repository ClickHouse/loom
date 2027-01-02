import type { MouseEvent, ReactNode } from "react";

/** What a list row shows around its open button, which holds only the row's name. A part
 *  lifted over that button for its tooltip (a badge, a time) opens the row when pressed. */
export function RowBody({ className, children }: { className?: string; children: ReactNode }) {
  const openRow = (e: MouseEvent<HTMLDivElement>) => {
    if ((e.target as Element).closest("a, button")) return;
    const open = e.currentTarget.querySelector<HTMLElement>("[data-row-open]");
    open?.focus();
    open?.click();
  };
  return (
    // biome-ignore lint/a11y/noStaticElementInteractions: a pointer's second way to the open button inside, which the keyboard reaches
    <div role="presentation" className={`row-body ${className ?? ""}`} onClick={openRow}>
      {children}
    </div>
  );
}
