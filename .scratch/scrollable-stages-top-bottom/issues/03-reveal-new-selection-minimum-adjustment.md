# 03: New selection revealed with minimum scroll adjustment

**What to build:** As a pipeline author who adds a stage, adds a job, moves a stage, or moves a job to another stage, I see the new selection revealed in the rail with the smallest possible scroll adjustment, so my place in the list is disturbed as little as possible. Every other action — selecting a job that is already visible, applying changes to a job, opening or closing a stage menu — preserves the current scroll position exactly. Revealing only ever adjusts the rail list; it never scrolls the page.

**Blocked by:** 02: Rail scroll position survives editor re-renders

**Status:** ready-for-agent

- [x] Adding a stage, adding a job, moving a stage up or down, and moving a job to a different stage via the Stage dropdown in the job form each reveal the new selection (the dropdown case only when the job actually moves to a different stage)
- [x] The adjustment is minimal: unchanged when the target is already fully visible; the target's top aligned when it is above the visible area or taller than the viewport; scrolled just enough to align its bottom when it extends below; always clamped so it never scrolls past either end of the list
- [x] Selecting a visible job, applying changes, and toggling a stage menu request no reveal and preserve the position exactly
- [x] No mechanism that would also scroll the page is used anywhere
