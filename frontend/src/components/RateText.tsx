import { rateWords, type KnowledgeSourceRate } from "../lib/knowledgeSources";
import { ListTime } from "./ui/ListTime";
import { TipTarget } from "./ui/TipTarget";

/** A source's upstream rate in the Library's Rate words: a pause's end as a list time, so
 *  one instant reads alike on every page, and the budget's limit in its tooltip. */
export function RateText({ rate }: { rate: KnowledgeSourceRate | null | undefined }) {
  const words = rateWords(rate);
  const value = words.time ? (
    <>
      {`${words.lead} `}
      <ListTime time={words.time} quiet />
    </>
  ) : (
    words.text
  );
  return words.tip ? (
    <TipTarget tip={words.tip} underline>
      {value}
    </TipTarget>
  ) : (
    <>{value}</>
  );
}
