import { describe, expect, it } from "vitest";
import { driftText } from "./Autonomy";

describe("driftText", () => {
  it("shows the level against the limit, and a dash when there is no alarm", () => {
    expect(driftText(45.06, 2000)).toBe("45 / 2,000");
    expect(driftText(null, 2000)).toBe("-");
    expect(driftText(12, 0)).toBe("-");
  });
});
