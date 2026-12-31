/**
 * The filter row's state lives in the page's address: each control's key reads back as it
 * was set, a reload keeps it, and the source names an address holds are bounded as a search
 * takes them.
 */
import { act, cleanup, render } from "../test/rtl";
import { afterEach, describe, expect, it } from "vitest";
import { dayBound } from "../components/DateRange";
import {
  PASSAGE_FILTER_KEYS,
  type PassageFilterState,
  SOURCES_MAX,
  passageFiltersSent,
  usePassageFilters,
} from "./LibraryPassageFilters";

/** The hook's latest answer, read from a component that renders nothing. */
function mounted() {
  const seen: { current: ReturnType<typeof usePassageFilters> | null } = { current: null };
  function Probe() {
    seen.current = usePassageFilters();
    return null;
  }
  render(<Probe />);
  return () => {
    if (!seen.current) throw new Error("the hook did not render");
    return seen.current;
  };
}

const query = () => Object.fromEntries(new URLSearchParams(window.location.search));

describe("usePassageFilters", () => {
  afterEach(() => {
    cleanup();
    history.replaceState(null, "", "/");
  });

  // Fails when a control's state goes under another key, holds another value, or is lost on
  // a reload.
  it("keeps every control in its address key and reads it back", () => {
    const hook = mounted();
    const set: Partial<PassageFilterState> = {
      from: "2026-03-01",
      to: "2026-03-31",
      date: "created",
      allTags: true,
      words: true,
      recent: true,
      allWords: true,
      exact: "x-ab-12",
      whole: true,
      folder: "docs/",
      sources: ["wiki", "drive"],
      facets: "component:billing",
    };
    act(() => hook().set(set));
    expect(query()).toEqual({
      passage_from: "2026-03-01",
      passage_to: "2026-03-31",
      passage_date: "created",
      passage_tags: "all",
      passage_mode: "words",
      passage_order: "recent",
      passage_match: "all",
      passage_text: "x-ab-12",
      passage_whole: "whole",
      passage_folder: "docs/",
      passage_source: "wiki,drive",
      passage_facets: "component:billing",
    });
    expect(Object.values(PASSAGE_FILTER_KEYS).sort()).toEqual(Object.keys(query()).sort());
    // A reload reads the same row back.
    cleanup();
    const reloaded = mounted();
    expect(reloaded().state).toEqual(set);
    act(() => reloaded().clear());
    expect(window.location.search).toBe("");
    expect(reloaded().state.sources).toEqual([]);
  });

  // Fails when an address can hold more names than a search takes, or the same one twice.
  it("reads at most the names a search takes, each once", () => {
    const names = Array.from({ length: SOURCES_MAX + 5 }, (_, i) => `s${i}`);
    history.replaceState(null, "", `/?passage_source=${["s0", ...names].join(",")}`);
    const hook = mounted();
    expect(hook().state.sources).toEqual(names.slice(0, SOURCES_MAX));
    act(() => hook().set({ sources: names }));
    expect(query().passage_source.split(",")).toHaveLength(SOURCES_MAX);
  });
});

describe("passageFiltersSent", () => {
  const row: PassageFilterState = {
    from: "",
    to: "",
    date: "",
    allTags: false,
    words: false,
    recent: false,
    allWords: false,
    exact: "",
    whole: false,
    folder: "",
    sources: [],
    facets: "",
  };

  // Fails when Whole identifier or a date basis is sent where it narrows nothing, Default
  // sends a basis, the order is dropped in a mode, or a search at a record time, which
  // refuses them, is sent the order, a source or a date basis.
  it("sends Whole with a text, a date basis with a day, and the order and sources but at a record time", () => {
    expect(passageFiltersSent({ ...row, whole: true }, [], false).whole).toBe(false);
    expect(passageFiltersSent({ ...row, whole: true, exact: "x-ab-12" }, [], false).whole).toBe(true);
    expect(passageFiltersSent({ ...row, date: "created" }, [], false).date).toBeUndefined();
    expect(passageFiltersSent({ ...row, date: "created", from: "2026-03-01" }, [], false)).toMatchObject({
      date: "created",
      since: dayBound("2026-03-01"),
    });
    expect(passageFiltersSent({ ...row, date: "modified", to: "2026-03-31" }, [], false).date).toBe("modified");
    expect(passageFiltersSent({ ...row, from: "2026-03-01" }, [], false).date).toBeUndefined();
    expect(passageFiltersSent({ ...row, recent: true }, [], false).recent).toBe(true);
    expect(passageFiltersSent({ ...row, recent: true, words: true }, [], false).recent).toBe(true);
    expect(passageFiltersSent({ ...row, recent: true }, [], true).recent).toBe(false);
    expect(passageFiltersSent({ ...row, sources: ["wiki"] }, [], false).sources).toEqual(["wiki"]);
    expect(passageFiltersSent({ ...row, sources: ["wiki"] }, [], true).sources).toEqual([]);
    expect(passageFiltersSent({ ...row, date: "created", from: "2026-03-01" }, [], true)).toMatchObject({
      date: undefined,
      since: dayBound("2026-03-01"),
    });
  });
});
