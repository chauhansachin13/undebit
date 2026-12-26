import type { ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { StaticRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import Empty from "../Empty";
import Approvals from "./Approvals";
import Autonomy from "./Autonomy";
import Cases from "./Cases";

/** A page before the first answer of the API has come. */
const atFirst = (page: ReactElement) => renderToStaticMarkup(<StaticRouter location="/">{page}</StaticRouter>);

describe("a list whose rows have not come yet", () => {
  it.each([
    ["approvals", <Approvals />, "Nothing here"],
    ["cases", <Cases />, "No cases yet"],
    ["autonomy", <Autonomy />, "No labelled decisions yet"],
  ])("does not say that there is nothing: %s", (_name, page, nothing) => {
    const html = atFirst(page);
    expect(html).toContain("Loading…");
    expect(html).not.toContain(nothing);
    expect(html).not.toMatch(/\(0\)|\b0 case/);
  });

  it("says so once it is known, and does not claim it when the answer failed", () => {
    const shown = (loaded: boolean, failed: boolean) => renderToStaticMarkup(<Empty loaded={loaded} failed={failed}>Nothing here.</Empty>);
    expect(shown(true, false)).toContain("Nothing here.");
    expect(shown(true, true)).toContain("Nothing here."); // a later reload failed: the rows that were there still stand
    expect(shown(false, true)).toBe('<div class="empty">Not loaded.</div>');
  });
});
