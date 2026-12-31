import { describe, expect, it } from "vitest";
import {
  WORKER_MODE_WORDS,
  workerAccountStatusWords,
  workerApprovalStatusWords,
  workerCapabilityStatusWords,
  workerEnrollStatusWords,
  workerLinkStatusWords,
  workerModeLabel,
  workerResourcesStatusWords,
  workerStatusWords,
} from "./workerStatusWords";

describe("workerStatusWords", () => {
  // Fails when a status loses its sentence, or when an unknown word is dropped or
  // worded as a known one.
  it("each status has its words and an unknown one is shown as sent", () => {
    expect(workerStatusWords("ok")).toBe("Synced");
    expect(workerStatusWords("")).toBe("Not synced yet");
    expect(workerStatusWords("denied")).toBe("Access was denied at the source");
    expect(workerStatusWords("reconnect")).toBe("Needs reconnecting: disconnect, then connect your account again.");
    expect(workerStatusWords("owner_unavailable")).toBe("The owner's account is unavailable");
    expect(workerStatusWords("unavailable")).toBe("The source worker is unavailable");
    expect(workerStatusWords("overloaded")).toBe("The source worker is busy: it is tried again");
    expect(workerStatusWords("timeout")).toBe("The source worker did not answer in time");
    expect(workerStatusWords("unsupported")).toBe("The source worker cannot read a selected resource");
    expect(workerStatusWords("stale")).toBe("The source changed, or the preview expired: preview again.");
    expect(workerStatusWords("name_taken")).toBe("That name is taken in this place.");
    expect(workerStatusWords("quarantined")).toBe("quarantined");
    // A word that names an object member is a word like any other.
    expect(workerStatusWords("toString")).toBe("toString");
  });

  // Fails when Loom's refusal of an accounts op is blamed on the source, when a call that
  // changed nothing is said to be tried again, or when the other words lose their sentences.
  it("an accounts op's refusal is worded as Loom's own, and any other word as a status", () => {
    expect(workerAccountStatusWords("denied")).toBe("You cannot manage worker accounts in this collection.");
    expect(workerAccountStatusWords("overloaded")).toBe("Loom was busy and changed nothing: try again.");
    expect(workerAccountStatusWords("unavailable")).toBe("The source worker is unavailable");
    expect(workerAccountStatusWords("quarantined")).toBe("quarantined");
    expect(workerAccountStatusWords("toString")).toBe("toString");
  });

  // Fails when a mode loses its words, when its label is not the same words, or when a
  // mode a later server sends is dropped or worded as a known one.
  it("a mode has its words and its label, and an unknown mode is shown as sent", () => {
    expect([...WORKER_MODE_WORDS]).toEqual([
      ["live", "live reads"],
      ["snapshot", "snapshots"],
      ["selected_refresh", "scheduled refreshes"],
    ]);
    expect(workerModeLabel("live")).toBe("Live reads");
    expect(workerModeLabel("snapshot")).toBe("Snapshots");
    expect(workerModeLabel("selected_refresh")).toBe("Scheduled refreshes");
    expect(workerModeLabel("archive")).toBe("archive");
    expect(workerModeLabel("toString")).toBe("toString");
  });

  // Fails when Loom's refusal of the profile list or of an approval is blamed on the
  // source, when a refused change reads as a refused list, when a deployment with no
  // source worker is said to have an unavailable one, when a stale revoke is told to
  // save, or when another word reads as the status of a registration's turn, which
  // promises a retry neither call makes.
  it("an approval's refusal is Loom's own for a list and for a change, stale says to check and try again, unavailable says the deployment provisions no source workers, and any other word is shown as sent", () => {
    expect(workerApprovalStatusWords("denied", "list")).toBe("You cannot approve worker profiles in this collection.");
    expect(workerApprovalStatusWords("denied", "change")).toBe("Loom refused the change and stored nothing.");
    for (const call of ["list", "change"] as const) {
      expect(workerApprovalStatusWords("stale", call)).toBe(
        "This approval changed since it was shown. Check it and try again.",
      );
      expect(workerApprovalStatusWords("unavailable", call)).toBe("This deployment provisions no source workers.");
      expect(workerApprovalStatusWords("timeout", call)).toBe("timeout");
      expect(workerApprovalStatusWords("overloaded", call)).toBe("overloaded");
      expect(workerApprovalStatusWords("quarantined", call)).toBe("quarantined");
      expect(workerApprovalStatusWords("toString", call)).toBe("toString");
    }
  });

  // Fails when a refused read of what a server supports is blamed on the source, when an
  // answer that could not be read names a selected resource, when a read only the person
  // repeats is said to be tried again, or when the other words lose their sentences.
  it("a capabilities answer's refusal is worded for the account, and any other word as a status", () => {
    expect(workerCapabilityStatusWords("denied")).toBe("Not available for this account");
    expect(workerCapabilityStatusWords("unsupported")).toBe("This server's answer could not be read.");
    expect(workerCapabilityStatusWords("reconnect")).toBe(
      "Needs reconnecting: disconnect, then connect your account again.",
    );
    expect(workerCapabilityStatusWords("unavailable")).toBe("The source worker is unavailable");
    expect(workerCapabilityStatusWords("overloaded")).toBe("The source worker is busy: try again.");
    expect(workerCapabilityStatusWords("timeout")).toBe("The source worker did not answer in time");
    expect(workerCapabilityStatusWords("quarantined")).toBe("quarantined");
    expect(workerCapabilityStatusWords("toString")).toBe("toString");
  });

  // Fails when a server that only lists, or is only searched, is said to offer neither, when
  // a refused listing is blamed on the source or said to be tried again, or when the other
  // words lose their sentences.
  it("an unsupported listing and an unsupported search each say which way is left", () => {
    expect(workerResourcesStatusWords("unsupported", false)).toBe(
      "This server does not list its resources. Search for them, or type the ids.",
    );
    expect(workerResourcesStatusWords("unsupported", true)).toBe(
      "This server cannot be searched. Clear the box to see its list, or type the ids.",
    );
    for (const searched of [false, true]) {
      expect(workerResourcesStatusWords("denied", searched)).toBe("Not available for this account");
      expect(workerResourcesStatusWords("reconnect", searched)).toBe(
        "Needs reconnecting: disconnect, then connect your account again.",
      );
      expect(workerResourcesStatusWords("unavailable", searched)).toBe("The source worker is unavailable");
      expect(workerResourcesStatusWords("overloaded", searched)).toBe("The source worker is busy: try again.");
      expect(workerResourcesStatusWords("timeout", searched)).toBe("The source worker did not answer in time");
      expect(workerResourcesStatusWords("quarantined", searched)).toBe("quarantined");
      expect(workerResourcesStatusWords("toString", searched)).toBe("toString");
    }
  });

  // Fails when a refused enrollment guesses which check refused or reads as a sync's
  // status, or when a word with no sentence of its own loses the shared one.
  it("an enrollment's answer is worded for the connection, and any other word as a status", () => {
    expect(workerEnrollStatusWords("ok")).toBe("Your account is connected.");
    expect(workerEnrollStatusWords("denied")).toBe(
      "This connection cannot be enrolled here. Check the ID and the generation with your operator.",
    );
    expect(workerEnrollStatusWords("overloaded")).toBe(
      "An enrollment is still running or the worker is busy: try again in a moment.",
    );
    expect(workerEnrollStatusWords("unavailable")).toBe("This profile cannot enroll accounts now.");
    expect(workerEnrollStatusWords("timeout")).toBe("The source worker did not answer in time");
    expect(workerEnrollStatusWords("toString")).toBe("toString");
  });

  // Fails when a refused link or unlink is worded with another act's sentence, names the
  // check that refused, or when a word with no sentence of its own loses the shared one.
  it("a link's and an unlink's refusal are each worded for their act", () => {
    expect(workerLinkStatusWords("denied", "link")).toBe(
      "This account cannot be linked to this source. Choose another of your accounts, or ask the source's owner or your operator.",
    );
    expect(workerLinkStatusWords("overloaded", "link")).toBe("Loom was busy and changed nothing: try again.");
    expect(workerLinkStatusWords("unavailable", "link")).toBe("This deployment serves no team reads.");
    expect(workerLinkStatusWords("denied", "unlink")).toBe("Loom refused: you cannot unlink from this source here.");
    expect(workerLinkStatusWords("denied", "unlink-reader")).toBe(
      "Loom refused: you cannot end that reader's link here, or the source is gone.",
    );
    for (const verb of ["link", "unlink", "unlink-reader"] as const) {
      if (verb !== "link") {
        expect(workerLinkStatusWords("overloaded", verb)).toBe("Another change to the link landed first: try again.");
        expect(workerLinkStatusWords("unavailable", verb)).toBe("This deployment provisions no source workers.");
      }
      expect(workerLinkStatusWords("timeout", verb)).toBe("The source worker did not answer in time");
      expect(workerLinkStatusWords("toString", verb)).toBe("toString");
    }
  });
});
