# 02: Rail scroll position survives editor re-renders

**What to build:** As a pipeline author, the rail keeps the scroll position I left it at when the editor re-renders (for example after selecting a job or applying changes), so I do not lose my place. If the list shrank and the old position no longer fits, the restored position is clamped into range instead of overshooting. Nothing about the rail's scroll position enters the pipeline definition: saving a pipeline, or generating YAML from the editor, produces exactly the payload it produced before this change.

**Blocked by:** 01: Scrollable stages rail with pinned header

**Status:** ready-for-agent

- [x] The scroll position is captured before the editor replaces its DOM and restored (clamped) afterwards, so re-renders preserve it
- [x] The position is also tracked live while the user scrolls, via a capture-phase delegated listener (scroll events do not bubble) checked to be inside the rail list
- [x] The two rail fields exist only in in-memory editor state (`railScrollTop` initially `0`, `railRevealPending` initially `false`, set when editor state is built from a pipeline definition) and are absent from the saved payload and anything persisted
- [x] The clamp helper is pure arithmetic, loaded before the editor script in the page, and usable from Node tests without a DOM
