// How well lib/topic-shift.mjs tells a change of topic from a follow-up, over labelled
// sessions ({paths, prompts: [{text, shift}]}, fixtures/topic-shift.json). `paths` are the
// files the session read, all of them from its first prompt on: a follow-up that names
// another one points the agent at a file it has not opened.

import { askedTopic, newTopic, pathKeys, topicStep } from "../lib/topic-shift.mjs";

/** Replay each session's prompts through the gate, recalling where it says so, as
 *  hooks/loom-prompt-recall.mjs does. The first prompt is recalled and not scored. A
 *  positive is a recall: {precision, recall, quiet, tp, fp, fn, tn, misses}. `quiet` is the
 *  share of follow-ups with none, and `misses` are the prompts it got wrong. */
export function score(sessions) {
  const n = { tp: 0, fp: 0, fn: 0, tn: 0 };
  const misses = [];
  for (const { id, paths, prompts } of sessions) {
    const read = paths.flatMap(pathKeys);
    let state = newTopic();
    prompts.forEach(({ text, shift }, i) => {
      const step = topicStep(text, state, { seenPaths: () => read });
      state = step.fire || i === 0 ? askedTopic(step.state, { counted: i > 0, now: i }) : step.state;
      if (i === 0) return;
      n[`${step.fire === shift ? "t" : "f"}${step.fire ? "p" : "n"}`] += 1;
      if (step.fire !== shift) misses.push({ id, shift, why: step.why, text });
    });
  }
  return {
    precision: n.tp / (n.tp + n.fp),
    recall: n.tp / (n.tp + n.fn),
    quiet: n.tn / (n.tn + n.fp),
    ...n,
    misses,
  };
}
