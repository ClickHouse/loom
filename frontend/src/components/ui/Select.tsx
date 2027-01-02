import { useId, useLayoutEffect } from "react";
import { Select as ClickSelect, type SelectProps } from "@clickhouse/click-ui/Select";

/** Click UI's Select for a field named by `triggerProps["aria-label"]`. On the trigger that
 *  label would hide the value it shows, so the trigger is named by both: "Status Live". */
export function Select({ id, triggerProps, ...props }: SelectProps) {
  const ownId = useId();
  const triggerId = id ?? ownId;
  const valueId = `${triggerId}-value`;
  // Click UI gives the value no id. Its icon, the trigger's other child, would read "sort".
  useLayoutEffect(() => {
    document.getElementById(triggerId)?.firstElementChild?.setAttribute("id", valueId);
  }, [triggerId, valueId]);
  const named = triggerProps?.["aria-label"] && { "aria-labelledby": `${triggerId} ${valueId}` };
  return <ClickSelect {...props} id={triggerId} triggerProps={{ ...triggerProps, ...named }} />;
}
Select.Item = ClickSelect.Item;
Select.Group = ClickSelect.Group;
