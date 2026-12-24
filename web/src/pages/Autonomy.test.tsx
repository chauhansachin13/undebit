import { describe, expect, it } from "vitest";
import type { StratumRow } from "../api";
import { driftText, noCertificates, standing } from "./Autonomy";

describe("driftText", () => {
  it("shows the level against the limit, and a dash when there is no alarm", () => {
    expect(driftText(45.06, 2000)).toBe("45 / 2,000");
    expect(driftText(null, 2000)).toBe("-");
    expect(driftText(12, 0)).toBe("-");
  });
});

describe("standing", () => {
  const row: StratumRow = {
    stratum: "upi.p2p_not_credited|REVERSE_DEBIT|<=2k|v=abc",
    n: 400,
    wrong: 0,
    certified: true,
    revoked: false,
    revoke_reason: null,
    upper_bound: 0.009,
    needs_more: null,
    certified_at: null,
  };

  it("does not call a kind of case autonomous while overdue answers keep people deciding it", () => {
    expect(standing(row).label).toBe("Autonomous");
    expect(standing({ ...row, paused: "0 audits open, the oldest request 80 h old" })).toEqual({
      label: "Paused",
      tone: "warn",
      why: "Answers are overdue: 0 audits open, the oldest request 80 h old",
    });
  });

  it("says why autonomy was taken away", () => {
    expect(standing({ ...row, certified: false, revoked: true, revoke_reason: "error rate rose recently" })).toEqual({
      label: "Revoked",
      tone: "bad",
      why: "error rate rose recently",
    });
    expect(standing({ ...row, certified: false }).label).toBe("Shadow mode");
  });

  it("does not say 'not earned yet' about a certificate that was taken away", () => {
    const fresh = { ...row, certified: false };
    expect(noCertificates([fresh])).toContain("has not earned any certificates yet");
    expect(noCertificates([fresh, { ...fresh, revoked: true }])).toContain("holds no certificate at the moment");
  });
});
