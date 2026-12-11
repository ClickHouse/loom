import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import { useStore } from "../lib/state";
import { REWRITTEN_SINCE, REWRITTEN_SINCE_WHY } from "../lib/stewardship";
import { TipTarget } from "./ui";

/**
 * The mark of a document whose text was stored again after its last review under the
 * reviewed content hash, with a link to the document. It is drawn beside the state's badge,
 * never in its place: the review still stands. `onOpen` runs after the link navigates, for a
 * dialog that closes itself.
 */
export function RewrittenSinceMark({ uri, onOpen }: { uri: string; onOpen?: () => void }) {
  const navigate = useStore((s) => s.navigate);
  return (
    <>
      <TipTarget tip={REWRITTEN_SINCE_WHY}>
        <Badge text={REWRITTEN_SINCE} state="info" size="sm" />
      </TipTarget>
      <Link
        component="button"
        type="button"
        size="sm"
        onClick={() => {
          navigate("knowledge", { query: { doc: uri } });
          onOpen?.();
        }}
      >
        Open the document
      </Link>
    </>
  );
}
