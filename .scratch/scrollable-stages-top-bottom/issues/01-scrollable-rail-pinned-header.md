# 01: Scrollable stages rail with pinned header

**What to build:** As a pipeline author with a long pipeline, I scroll the stages rail on its own so every stage and job is reachable, while the "Stages (top → bottom)" heading and the "+ Stage" button stay visible at all times. The rail sticks in the viewport while the page scrolls past the editor header and metadata rows. On a narrow screen (720 px and below) the rail returns to normal page flow: the page scrolls as a whole, with no second inner scroll box. Using the rail never scrolls the page itself.

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

- [x] The heading and "+ Stage" button sit outside the scrolling list, and the stage cards render inside it
- [x] The rail is a sticky, viewport-height flex column (`top: 0`, `align-self: start`, `max-height: 100vh`), and only the inner list scrolls (`overflow-y: auto`, `flex: 1 1 auto`, `min-height: 0`)
- [x] The native scrollbar remains visible — no rule hides it
- [x] At 720 px and below, in a media block placed after the base rail rules, the rail is static with no max-height and the inner list has `overflow: visible`, so the page scrolls naturally
- [ ] Manual browser check: header stays pinned and rail sticks while the page scrolls on a long pipeline (the repository has no browser harness)
