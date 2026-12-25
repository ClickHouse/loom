import { type ReactNode, useId, useState } from "react";
import { useFold } from "../../lib/folds";
import { SectionHeading } from "../ui/SectionHeading";

/** A panel folded until a person opens it. With a `name` the browser remembers it open;
 *  without one it is folded again on each view. Its body mounts on the first open, so its
 *  read is made only then, and stays mounted after. `level` places its heading in the
 *  outline it is drawn in. */
export function FoldedPanel({
  name,
  label,
  level = 3,
  children,
}: {
  name?: string;
  label: string;
  level?: 3 | 4;
  children: () => ReactNode;
}) {
  const [open, toggle] = useFold(name);
  const [opened, setOpened] = useState(open);
  const heading = useId();
  const body = useId();
  return (
    <section aria-labelledby={heading} className="border-t border-border pt-2">
      <SectionHeading
        id={heading}
        level={level}
        label={label}
        fold={{
          open,
          onToggle: () => {
            setOpened(true);
            toggle();
          },
          controls: body,
        }}
      />
      <div id={body} hidden={!open} className="pb-3">
        {opened && children()}
      </div>
    </section>
  );
}
