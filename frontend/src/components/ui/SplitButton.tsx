import type { ComponentProps } from "react";
import { SplitButton as ClickSplitButton } from "@clickhouse/click-ui/SplitButton";

export type SplitButtonProps = ComponentProps<typeof ClickSplitButton> & {
  /** The menu half's name ("More actions for acme/loom"). */
  menuLabel: string;
};

export function SplitButton({ type = "secondary", modal = false, ...rest }: SplitButtonProps) {
  return (
    <span className="split-button contents">
      <ClickSplitButton type={type} modal={modal} {...rest} />
    </span>
  );
}
