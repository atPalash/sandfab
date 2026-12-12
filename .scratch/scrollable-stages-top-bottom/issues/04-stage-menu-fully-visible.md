# 04: Open stage menu fully visible at the bottom of the rail

**What to build:** As a pipeline author, when the rail is scrolled and I open a stage menu on the last visible stage, the full menu stays inside the viewport and every item is reachable and clickable, instead of being clipped by the rail's scroll container. This works in both the Edit pipeline and Create pipeline views, which share the editor view.

**Blocked by:** 01: Scrollable stages rail with pinned header; 02: Rail scroll position survives editor re-renders

**Status:** ready-for-agent

- [x] The open menu is pinned with `position: fixed` and placed fully inside the viewport: below its button when the whole menu fits, above it when it does not but fits there, and clamped when neither side fits (defaults: gap 4, margin 8)
- [x] Horizontally the menu's right edge aligns with its button's right edge, clamped so the menu stays inside the viewport
- [x] Placement is re-applied after every editor render, on rail scroll, and on window resize, in both Edit and Create pipeline views
- [x] Placement is a no-op when no stage menu is open or the button/menu element cannot be found
- [ ] Manual browser check: open the menu on the last visible stage at the bottom edge of the viewport and reach every item (the repository has no browser harness)
