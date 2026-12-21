import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { SandboxNote } from "./App";

describe("sandbox note", () => {
  it("warns that what visitors type is visible to everyone", () => {
    const text = renderToStaticMarkup(<SandboxNote />);
    expect(text).toContain("Everything typed here is visible to everyone");
    expect(text).toContain("do not enter real account numbers, UPI IDs or phone numbers");
  });
});
