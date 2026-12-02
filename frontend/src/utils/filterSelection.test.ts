import { describe, expect, it } from "vitest";
import {
  getExtensionSelectionUpdates,
  getMinimumSizeKb,
} from "./filterSelection";

describe("filter selection helpers", () => {
  it("maps dropdown values to updates for every available extension", () => {
    expect(getExtensionSelectionUpdates([".jpg", ".png"], [".png"])).toEqual([
      { extension: ".jpg", checked: false },
      { extension: ".png", checked: true },
    ]);
  });

  it("uses the latest selected size and resets to any size when cleared", () => {
    expect(getMinimumSizeKb(["5", "25"])).toBe(25);
    expect(getMinimumSizeKb([])).toBe(0);
  });
});
