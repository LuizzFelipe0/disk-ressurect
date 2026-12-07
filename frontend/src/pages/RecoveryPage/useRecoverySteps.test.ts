// @vitest-environment jsdom
import { act, renderHook } from "@testing-library/react";
import { expect, it } from "vitest";
import { useRecoverySteps } from "./useRecoverySteps";

it("tracks available steps independently of the visited catalog", () => {
  const { result, rerender } = renderHook(
    ({ volume, catalog, count }) => useRecoverySteps(volume, catalog, count),
    { initialProps: { volume: false, catalog: false, count: 0 } },
  );
  expect(result.current.highestAvailableStep).toBe(1);
  rerender({ volume: true, catalog: false, count: 0 });
  expect(result.current.highestAvailableStep).toBe(2);
  rerender({ volume: true, catalog: true, count: 0 });
  expect(result.current.highestAvailableStep).toBe(3);
  expect(result.current.catalogStepVisited).toBe(false);
  act(() => result.current.setActiveStep(3));
  rerender({ volume: true, catalog: true, count: 1 });
  expect(result.current.highestAvailableStep).toBe(4);
  act(() => result.current.setActiveStep(2));
  expect(result.current.catalogStepVisited).toBe(true);
  expect(result.current.activeStep).toBe(2);
});
