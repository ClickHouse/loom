// Shared vitest setup: jest-dom matchers on `expect`, and an unmount after every test so
// one test's DOM never leaks into the next.
import "@testing-library/jest-dom/vitest";
import { cleanup, configure } from "@testing-library/react";
import { afterEach } from "vitest";

// A `findBy*` or `waitFor` waits up to 3 s: on a busy runner a render behind a debounce or a lazy import
// outlasts Testing Library's 1 s. Under the 5 s test timeout, so a missing element fails with the query's message.
configure({ asyncUtilTimeout: 3000 });

// jsdom has no ResizeObserver; Radix's popper and TextClamp's measurement
// both ask for one. A no-op keeps them constructible — nothing in jsdom has a size to
// observe anyway.
if (typeof globalThis.ResizeObserver === "undefined") {
  class ResizeObserverStub implements ResizeObserver {
    constructor(_callback: ResizeObserverCallback) {
      /* no layout in jsdom */
    }
    observe(): void {
      /* no layout in jsdom */
    }
    unobserve(): void {
      /* no layout in jsdom */
    }
    disconnect(): void {
      /* no layout in jsdom */
    }
  }
  globalThis.ResizeObserver = ResizeObserverStub;
}

// jsdom has no scrolling; delayed transcript navigation still calls this method.
Element.prototype.scrollIntoView = () => {};

// Fail the test that triggers a React warning about invalid nesting (such as a <div>
// inside a <p>) or a ref passed to a component that cannot accept it.
const MARKUP_WARNINGS = /validateDOMNesting|cannot be given refs/;
const markupWarnings: string[] = [];
const consoleError = console.error.bind(console);
console.error = (...args: unknown[]) => {
  const text = args.map(String).join(" ");
  if (MARKUP_WARNINGS.test(text)) markupWarnings.push(text.split("\n")[0]);
  consoleError(...args);
};

afterEach(() => {
  cleanup();
  const found = markupWarnings.splice(0);
  if (found.length > 0) throw new Error(`React markup warning: ${found.join(" | ")}`);
});
