import { Button } from "@clickhouse/click-ui/Button";
import { useStore } from "../../lib/state";

export function ReviewItemLinks({ memoriesOnly = false }: { memoriesOnly?: boolean }) {
  const navigate = useStore((s) => s.navigate);
  return (
    <>
      <Button type="secondary" htmlType="button" onClick={() => navigate("memories")}>
        Open Memories
      </Button>
      {!memoriesOnly && (
        <Button type="secondary" htmlType="button" onClick={() => navigate("knowledge")}>
          Open Documents
        </Button>
      )}
    </>
  );
}
