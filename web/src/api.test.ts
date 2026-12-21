import { describe, expect, it } from "vitest";
import { keepTransaction, type CaseDetail, type TxnSummary } from "./api";

const txn: TxnSummary = {
  txn_id: "txn_00001_0",
  date: "2026-12-20",
  amount_rupees: 1850,
  counterparty: "Test Shop",
  rail: "UPI",
  flow: "P2M",
  status: "FAILED",
  utr: "000000000001",
  domestic: true,
};

function detail(id: string, transaction?: TxnSummary | null): CaseDetail {
  return {
    id,
    reference: "UDB-261221-TEST01",
    status: "RESOLVED",
    route: null,
    decision: "HUMAN",
    channel: "app",
    customer_id: "cus_00001",
    txn_id: "txn_00001_0",
    message: null,
    stratum: null,
    flags: [],
    created_at: "2026-12-21T10:00:00+00:00",
    updated_at: "2026-12-21T10:05:00+00:00",
    intent: null,
    intent_confidence: null,
    reply: null,
    resolved_at: null,
    events: [],
    proposals: [],
    approvals: [],
    executions: [],
    transaction,
  };
}

describe("keepTransaction", () => {
  it("keeps the payment on screen when the decision answer has none", () => {
    expect(keepTransaction(detail("case_1"), detail("case_1", txn)).transaction).toEqual(txn);
    expect(keepTransaction(detail("case_1", null), detail("case_1", txn)).transaction).toEqual(txn);
  });

  it("takes the payment from the answer when it has one", () => {
    const newer = { ...txn, status: "REVERSED" };
    expect(keepTransaction(detail("case_1", newer), detail("case_1", txn)).transaction).toEqual(newer);
  });

  it("never carries a payment over to another case", () => {
    expect(keepTransaction(detail("case_2"), detail("case_1", txn)).transaction).toBeUndefined();
    expect(keepTransaction(detail("case_1"), null).transaction).toBeUndefined();
  });
});
