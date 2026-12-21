// Formatting helpers (Indian digit grouping, dates in India time, readable action names).

export function rupees(paise: number): string {
  const sign = paise < 0 ? "-" : "";
  const abs = Math.abs(paise);
  const whole = Math.floor(abs / 100);
  const frac = abs % 100;
  const s = whole.toString();
  let grouped = s;
  if (s.length > 3) {
    const head = s.slice(0, -3);
    const tail = s.slice(-3);
    grouped = head.replace(/\B(?=(\d{2})+(?!\d))/g, ",") + "," + tail;
  }
  return `${sign}₹${grouped}${frac ? "." + frac.toString().padStart(2, "0") : ""}`;
}

export function when(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  return d.toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

const ACTION_NAMES: Record<string, string> = {
  WAIT_FOR_AUTO_REVERSAL: "Wait for network reversal",
  REVERSE_DEBIT: "Refund the debit",
  PAY_COMPENSATION: "Pay compensation",
  RAISE_BENEFICIARY_DISPUTE: "Raise dispute with other bank",
  CLOSE_NO_ACTION: "Close, nothing owed",
  ESCALATE_TO_HUMAN: "Hand to a person",
};

export function actionName(code: string): string {
  return ACTION_NAMES[code] ?? code.replaceAll("_", " ").toLowerCase();
}

const STATUS_NAMES: Record<string, string> = {
  OPEN: "Open",
  INVESTIGATING: "Investigating",
  AWAITING_APPROVAL: "Needs approval",
  WAITING_ON_RAIL: "Waiting on network",
  RESOLVED: "Resolved",
  ESCALATED: "With a person",
  REJECTED: "Closed",
};

export function statusName(code: string): string {
  return STATUS_NAMES[code] ?? code;
}

export function statusTone(code: string): "neutral" | "warn" | "good" | "info" | "bad" {
  switch (code) {
    case "AWAITING_APPROVAL":
      return "warn";
    case "RESOLVED":
      return "good";
    case "WAITING_ON_RAIL":
      return "info";
    case "ESCALATED":
      return "bad";
    default:
      return "neutral";
  }
}
