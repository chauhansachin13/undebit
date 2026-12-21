import { actionName } from "./format";

const BANDS: Record<string, string> = {
  "<=2k": "up to ₹2,000",
  "<=10k": "up to ₹10,000",
  "<=1L": "up to ₹1 lakh",
  ">1L": "over ₹1 lakh",
};

/** A stratum key "rule|ACTION+ACTION|band" shown as the rule plus readable actions and amount band. */
export default function StratumLabel({ value }: { value: string }) {
  const [rule = "", actions = "", band = ""] = value.split("|");
  return (
    <div title={value}>
      <div className="mono">{rule}</div>
      <div className="muted" style={{ fontSize: 12.5 }}>
        {actions
          .split("+")
          .filter(Boolean)
          .map((a) => actionName(a).toLowerCase())
          .join(" + ")}
        {band && ` · ${BANDS[band] ?? band}`}
      </div>
    </div>
  );
}
