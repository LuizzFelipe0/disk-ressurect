// @vitest-environment jsdom
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ExpandedDiscoveryResult } from "../../types/recovery";
import { ExpandedPhysicalDiscoveryPanel, getTierCoverage } from "./index";

afterEach(cleanup);

const result: ExpandedDiscoveryResult = {
  status: "stopped",
  stopReason: "time_budget",
  sourceIdentity: "synthetic-source-id",
  volumeStart: 4096,
  volumeEnd: 4096 + 500 * 1024 ** 3,
  allocationEvidence: "unavailable_or_invalid",
  tiers: {
    unknown_allocation: {
      eligibleBytes: 8 * 1024 ** 2,
      scannedBytes: 0,
      pendingBytes: 499052969984,
      stopReason: "time_budget",
      rangeTruncated: true,
      candidateCount: 1,
    },
  },
  candidates: [{
    offset: 8192,
    extension: ".png",
    sizeBytes: 1024,
    sha256: "a".repeat(64),
    allocationStatuses: ["unknown_allocation"],
    structuralStatus: "format_structure_valid",
    historicalAttribution: "unverified",
  }],
  sourceReadBytes: 0,
  requestedSourceBytes: 0,
  sourceReadOperations: 0,
  uniqueSourceBytes: 0,
  scanBytes: 0,
  candidateValidationBytes: 0,
  peakCandidateBufferBytes: 0,
  pendingRangeBytes: 499052969984,
  elapsedSeconds: 2,
};

const renderPanel = (overrides: Partial<React.ComponentProps<typeof ExpandedPhysicalDiscoveryPanel>> = {}) => {
  const props: React.ComponentProps<typeof ExpandedPhysicalDiscoveryPanel> = {
    language: "en-US",
    result: null,
    busy: false,
    attempted: false,
    running: false,
    onRun: vi.fn(),
    onCancel: vi.fn(),
    ...overrides,
  };
  return { ...render(<ExpandedPhysicalDiscoveryPanel {...props} />), props };
};

describe("ExpandedPhysicalDiscoveryPanel", () => {
  it("starts collapsed and requires explicit consent before running", () => {
    const { props } = renderPanel();
    const section = screen.getByText("Expanded physical discovery").closest("details");
    expect(section?.open).toBe(false);
    expect(screen.getByRole("checkbox").closest("details")?.open).toBe(false);

    fireEvent.click(screen.getByText("Expanded physical discovery"));
    const consent = screen.getByRole("checkbox", { name: /current file data/ });
    const run = screen.getByRole("button", { name: "Run bounded discovery" });
    expect((run as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(consent);
    expect((run as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(run);
    expect(props.onRun).toHaveBeenCalledWith(true);
  });

  it("separates selected work from deferred scope and keeps technical identifiers collapsed", () => {
    renderPanel({ result });
    fireEvent.click(screen.getByText("Expanded physical discovery"));

    expect(screen.getByText("Stopped at a resource limit")).toBeTruthy();
    expect(screen.getByText("Allocation bitmap unavailable or invalid")).toBeTruthy();
    expect(screen.getByText("Unknown allocation")).toBeTruthy();
    expect(screen.getByText("Range scan work").nextElementSibling?.textContent).toContain("0 B");
    expect(screen.getByText("Selected for this pass").nextElementSibling?.textContent).toContain("8 MiB");
    const technical = screen.getByText("Technical details").closest("details");
    expect(technical?.open).toBe(false);

    fireEvent.click(screen.getByText("Technical details"));
    expect(screen.getByText("synthetic-source-id")).toBeTruthy();
    expect(screen.getByText("Volume byte offsets").nextElementSibling?.textContent)
      .toBe("4096–536870916096");
    expect(screen.getAllByText("time_budget")).toHaveLength(2);
  });

  it("does not permit a second attempt for the same catalog", () => {
    renderPanel({ attempted: true });
    fireEvent.click(screen.getByText("Expanded physical discovery"));
    fireEvent.click(screen.getByRole("checkbox", { name: /current file data/ }));
    expect((screen.getByRole("button", { name: "Run bounded discovery" }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText("This catalog has already been searched.")).toBeTruthy();
  });

  it("reports inconsistent tier counters without fabricating coverage", () => {
    expect(getTierCoverage({ eligibleBytes: 8, scannedBytes: 9, pendingBytes: 0 })).toMatchObject({
      consistent: false,
      potentialBytes: 0,
    });
    expect(getTierCoverage({ eligibleBytes: 100, scannedBytes: 0, pendingBytes: 499052969984 })).toMatchObject({
      consistent: true,
      selectedBytes: 100,
      pendingSelectedBytes: 100,
      deferredBytes: 499052969884,
      potentialBytes: 499052969984,
    });
    expect(getTierCoverage({ eligibleBytes: 8, scannedBytes: 0, pendingBytes: 101 }, 100).consistent).toBe(false);
  });
});
