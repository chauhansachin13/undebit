import { describe, expect, it } from "vitest";
import type { StratumRow } from "../api";
import { driftText, nothingRunsAlone, standing } from "./Autonomy";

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

  it("does not call a kind of case autonomous while something keeps people deciding it", () => {
    expect(standing(row).label).toBe("Autonomous");
    const why = "answers are overdue: 0 audits open, the oldest request 80 h old";
    expect(standing({ ...row, paused: why })).toEqual({ label: "Paused", tone: "warn", why });
  });

  it("says why autonomy was taken away", () => {
    expect(standing({ ...row, certified: false, revoked: true, revoke_reason: "error rate rose recently" })).toEqual({
      label: "Revoked",
      tone: "bad",
      why: "error rate rose recently",
    });
    expect(standing({ ...row, certified: false }).label).toBe("Shadow mode");
  });

  it("says that nothing runs alone whatever the reason: no answers yet, too few, revoked or lapsed", () => {
    const shadow = { ...row, certified: false };
    for (const strata of [[], [shadow], [{ ...shadow, revoked: true }], [{ ...shadow, n: 375, wrong: 1 }]]) {
      expect(nothingRunsAlone(strata, 374)).toBe(
        "This agent version holds no certificate at the moment. Every decision goes to a person until its kind of case earns one (374 correct answers with none wrong).",
      );
    }
    expect(nothingRunsAlone([shadow, row], 374)).toBeNull();
    const held = { ...row, paused: "the global kill switch is on" };
    expect(nothingRunsAlone([shadow, held], 374)).toBe(
      "Every decision goes to a person at the moment, also for the kinds of case with a certificate.",
    );
    expect(nothingRunsAlone([held, row], 374)).toBeNull();
  });
});
