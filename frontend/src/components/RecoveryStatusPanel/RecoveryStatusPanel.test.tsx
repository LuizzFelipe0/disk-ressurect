// @vitest-environment jsdom
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { RecoveryStatusPanel, getProgressPercent } from "./index";

afterEach(cleanup);

const defaults = {
  status: "Scanning disk…",
  progress: { stage: "scan", completed: 25, total: 100, message: "Scanning disk…" },
  error: "",
  busy: false,
  isAdministrator: true,
  partitionScanCanResume: false,
  selectedDiskNumber: "1",
  backendStatus: "ready" as const,
  onRetryScan: vi.fn(),
  onRequestDiskAccess: vi.fn(),
};

describe("RecoveryStatusPanel", () => {
  it("caps progress and handles an empty total", () => {
    expect(getProgressPercent(defaults.progress)).toBe(25);
    expect(getProgressPercent({ ...defaults.progress, completed: 140 })).toBe(100);
    expect(getProgressPercent({ ...defaults.progress, completed: -4 })).toBe(0);
    expect(getProgressPercent({ ...defaults.progress, total: 0 })).toBe(0);
    expect(getProgressPercent(null)).toBe(0);
  });

  it("shows progress and retries a resumable scan", () => {
    render(<RecoveryStatusPanel {...defaults} busy />);

    expect(screen.getByRole("status").textContent).toContain("Scanning disk…");
    const progress = screen.getByRole("progressbar", { name: "Recovery progress" });
    expect(progress.getAttribute("aria-valuenow")).toBe("25");
    expect(progress.getAttribute("aria-valuetext")).toBe("25%");
    expect(screen.getByRole("status").textContent).toContain("25/100");
    expect(progress.querySelector("span")).toBeNull();
    expect((progress.firstElementChild as HTMLElement).style.height).toBe("3rem");
  });

  it("allows a resumable scan to be retried while idle", () => {
    const onRetryScan = vi.fn();
    render(<RecoveryStatusPanel {...defaults} partitionScanCanResume onRetryScan={onRetryScan} />);
    fireEvent.click(screen.getByRole("button", { name: "Retry scan" }));
    expect(onRetryScan).toHaveBeenCalledTimes(1);
  });

  it("does not announce zero completion when the total is unknown", () => {
    render(<RecoveryStatusPanel {...defaults} busy progress={{ ...defaults.progress, total: 0 }} />);
    const progress = screen.getByRole("progressbar", { name: "Recovery progress" });
    expect(progress.getAttribute("aria-valuenow")).toBeNull();
    expect(progress.getAttribute("aria-valuetext")).toBeNull();
    expect(screen.getByText("No active progress")).toBeTruthy();
  });

  it("shows access, error, and backend notices with their actions", () => {
    const onRequestDiskAccess = vi.fn();
    render(<RecoveryStatusPanel
      {...defaults}
      isAdministrator={false}
      error="Disk read failed"
      backendStatus="error"
      onRequestDiskAccess={onRequestDiskAccess}
    />);

    expect(screen.getByRole("alert").textContent).toContain("Disk read failed");
    expect(screen.getByRole("button", { name: "Close" })).toBeTruthy();
    expect(screen.getByText("Administrator permission required")).toBeTruthy();
    expect(screen.getByText(/start another Python process/i)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Request disk access permission" }));
    expect(onRequestDiskAccess).toHaveBeenCalledTimes(1);
  });

  it("dismisses an error notice without hiding the underlying recovery state", () => {
    render(<RecoveryStatusPanel {...defaults} error="Disk read failed" />);

    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("progressbar", { name: "Recovery progress" })).toBeNull();
  });

  it("does not show an inactive progress indicator after an operation finishes", () => {
    render(<RecoveryStatusPanel {...defaults} busy={false} progress={defaults.progress} />);
    expect(screen.queryByRole("progressbar", { name: "Recovery progress" })).toBeNull();
    expect(screen.queryByText("No active progress")).toBeNull();
    expect(screen.queryByText("25/100 · 25%")).toBeNull();
  });
});
