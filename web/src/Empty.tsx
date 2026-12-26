import type { ReactNode } from "react";

/**
 * What stands in the place of an empty table. Until the first answer has come nothing is known, and the page must not
 * say that there is nothing: on a slow connection "nothing here" could stand over requests that wait for a person.
 */
export default function Empty({ loaded, failed, children }: { loaded: boolean; failed: boolean; children: ReactNode }) {
  return <div className="empty">{loaded ? children : failed ? "Not loaded." : "Loading…"}</div>;
}
