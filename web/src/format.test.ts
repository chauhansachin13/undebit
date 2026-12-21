import { describe, expect, it } from "vitest";
import { actionName, rupees, statusTone } from "./format";

describe("rupees", () => {
  it("uses Indian digit grouping", () => {
    expect(rupees(240000)).toBe("₹2,400");
    expect(rupees(123456700)).toBe("₹12,34,567");
    expect(rupees(1000000000)).toBe("₹1,00,00,000");
    expect(rupees(30050)).toBe("₹300.50");
    expect(rupees(-5000)).toBe("-₹50");
  });
});

describe("labels", () => {
  it("names actions and colours statuses", () => {
    expect(actionName("PAY_COMPENSATION")).toBe("Pay compensation");
    expect(statusTone("AWAITING_APPROVAL")).toBe("warn");
    expect(statusTone("RESOLVED")).toBe("good");
  });
});
