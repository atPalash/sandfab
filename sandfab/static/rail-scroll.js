// Pure scroll helpers for the editor stages rail. Loaded before app.js;
// also require()-able from Node tests (tests/rail-scroll.test.mjs).
(function (global) {
  "use strict";

  function maxScrollTop(scrollHeight, clientHeight) {
    return Math.max(0, scrollHeight - clientHeight);
  }

  function clampScrollTop(scrollTop, scrollHeight, clientHeight) {
    return Math.min(Math.max(0, scrollTop), maxScrollTop(scrollHeight, clientHeight));
  }

  // Smallest scrollTop that makes [targetTop, targetTop+targetHeight)
  // fully visible in a viewport of clientHeight scrolled by scrollTop.
  function revealScrollTop({ scrollTop, clientHeight, scrollHeight, targetTop, targetHeight }) {
    let next = scrollTop;
    if (targetHeight >= clientHeight || targetTop < scrollTop) {
      next = targetTop;
    } else if (targetTop + targetHeight > scrollTop + clientHeight) {
      next = targetTop + targetHeight - clientHeight;
    }
    return clampScrollTop(next, scrollHeight, clientHeight);
  }

  // Fixed placement for the stage menu: below its button unless that would
  // leave the viewport, then above; always clamped inside the viewport.
  function computeMenuPlacement({
    buttonTop, buttonBottom, buttonRight,
    menuWidth, menuHeight, viewportWidth, viewportHeight,
    gap = 4, margin = 8,
  }) {
    const belowTop = buttonBottom + gap;
    const aboveTop = buttonTop - gap - menuHeight;
    let top;
    let above = false;
    if (belowTop + menuHeight <= viewportHeight - margin) {
      top = belowTop;
    } else if (aboveTop >= margin) {
      top = aboveTop;
      above = true;
    } else {
      top = Math.min(
        Math.max(belowTop, margin),
        Math.max(margin, viewportHeight - margin - menuHeight),
      );
    }
    const left = Math.min(
      Math.max(buttonRight - menuWidth, margin),
      Math.max(margin, viewportWidth - margin - menuWidth),
    );
    return { top, left, above };
  }

  const RailScroll = { clampScrollTop, revealScrollTop, computeMenuPlacement };

  if (typeof window !== "undefined") window.RailScroll = RailScroll;
  if (typeof module !== "undefined" && module.exports) module.exports = RailScroll;
})(typeof window !== "undefined" ? window : globalThis);
