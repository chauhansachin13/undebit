// Smoke test: start the server over stdio, list its tools and call the read-only ones against a running API.
import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StdioClientTransport } from "@modelcontextprotocol/sdk/client/stdio.js";
import { fileURLToPath } from "node:url";

const transport = new StdioClientTransport({
  command: process.execPath,
  args: [fileURLToPath(new URL("./server.js", import.meta.url))],
  env: { ...process.env } as Record<string, string>,
});
const client = new Client({ name: "undebit-smoke", version: "0.1.0" });
await client.connect(transport);

const { tools } = await client.listTools();
console.log("tools:", tools.map((t) => t.name).join(", "));
let failed = 0;
for (const [name, args] of [
  ["autonomy_status", {}],
  ["explain_rule", { rail: "UPI", flow: "p2p" }],
  ["list_cases", { limit: 3 }],
  ["pending_approvals", {}],
  ["decide_case", { case_id: "case_missing", approval_id: "apr_missing", verdict: "reject", note: "short" }],
] as const) {
  const r = await client.callTool({ name, arguments: args });
  const text = (r.content as { text: string }[])[0]?.text ?? "";
  const expectError = name === "decide_case";
  const ok = expectError ? r.isError === true : !r.isError;
  if (!ok) failed++;
  console.log(`${ok ? "PASS" : "FAIL"} ${name}: ${text.slice(0, 120).replace(/\s+/g, " ")}`);
}
await client.close();
process.exit(failed ? 1 : 0);
