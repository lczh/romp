// OLD FINISHED CARDS (the user 2027-01-01). The feed keeps every finished card until it is cleared, and clearing is a gesture
// nobody makes: the board it was built for held 409 cards, 401 of them finished and 324 of those for over a week, each drawn in
// full on every page, the phone's included. Those now stand behind one line under the Completed header, "324 older finished
// cards", which a click opens. Nothing is cleared, and the column's number still counts them.

/** A finished card is old once this many seconds have passed since it finished. */
export const OLDER_S = 7 * 86400;

/** What the rule reads of a card: its column as the kernel files it, when it finished (a finished card's `t`; 0 when nobody knows)
 *  and whether a producer posted it. */
export interface OlderLike { column?: string | null; t?: number | null; notice?: unknown }

/** Is this an old finished card? A posted notice never is: it may carry a button nobody has pressed, and the notes of no session keep
 *  their place at the top. */
export function isOlder(a: OlderLike, now: number): boolean {
  return a.column === "completed" && !a.notice && !!a.t && a.t > 0 && now - a.t > OLDER_S;
}

/** The line's words. Open, it still says how many it can fold away. */
export function olderLabel(n: number, open: boolean): string {
  return (open ? "▾ " : "▸ ") + n + " older finished " + (n === 1 ? "card" : "cards");
}
