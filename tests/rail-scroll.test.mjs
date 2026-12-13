// Behaviour tests for the stages-rail scroll helpers (rail-scroll.js).
// Seam: the pure helpers app.js uses to (a) reveal a newly selected
// stage/job with the minimum rail scroll and (b) place the stage menu
// fully inside the viewport. Expected values are independent literals.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const RailScroll = require("../sandfab/static/rail-scroll.js");

test("reveal keeps position when target is already fully visible", () => {
  const got = RailScroll.revealScrollTop({
    scrollTop: 120, clientHeight: 300, scrollHeight: 900,
    targetTop: 150, targetHeight: 50,
  });
  assert.equal(got, 120);
});

test("reveal scrolls the minimum amount when target is partly below the fold", () => {
  // Visible window 0..300, target 270..330: only 30px more scrolling shows it.
  const got = RailScroll.revealScrollTop({
    scrollTop: 0, clientHeight: 300, scrollHeight: 900,
    targetTop: 270, targetHeight: 60,
  });
  assert.equal(got, 30);
});

test("reveal aligns the bottom of a target far below the fold", () => {
  const got = RailScroll.revealScrollTop({
    scrollTop: 0, clientHeight: 300, scrollHeight: 900,
    targetTop: 500, targetHeight: 60,
  });
  assert.equal(got, 260);
});

test("reveal aligns the top of a target above the fold", () => {
  const got = RailScroll.revealScrollTop({
    scrollTop: 400, clientHeight: 300, scrollHeight: 900,
    targetTop: 40, targetHeight: 60,
  });
  assert.equal(got, 40);
});

test("reveal never scrolls past the end of the list", () => {
  // Max scrollTop for 620px content in a 300px viewport is 320.
  const got = RailScroll.revealScrollTop({
    scrollTop: 0, clientHeight: 300, scrollHeight: 620,
    targetTop: 580, targetHeight: 40,
  });
  assert.equal(got, 320);
});

test("reveal aligns the top when target is taller than the viewport", () => {
  const got = RailScroll.revealScrollTop({
    scrollTop: 0, clientHeight: 300, scrollHeight: 900,
    targetTop: 450, targetHeight: 500,
  });
  assert.equal(got, 450);
});

test("clampScrollTop keeps a restored position inside the scrollable range", () => {
  assert.equal(RailScroll.clampScrollTop(500, 620, 300), 320);
  assert.equal(RailScroll.clampScrollTop(120, 620, 300), 120);
  assert.equal(RailScroll.clampScrollTop(-10, 620, 300), 0);
  assert.equal(RailScroll.clampScrollTop(120, 250, 300), 0);
});

test("stage menu opens below the button when it fits in the viewport", () => {
  const got = RailScroll.computeMenuPlacement({
    buttonTop: 100, buttonBottom: 124, buttonRight: 400,
    menuWidth: 138, menuHeight: 72, viewportWidth: 1024, viewportHeight: 600,
  });
  assert.deepEqual(got, { top: 128, left: 262, above: false });
});

test("stage menu opens above the button at the bottom edge of the viewport", () => {
  const got = RailScroll.computeMenuPlacement({
    buttonTop: 540, buttonBottom: 564, buttonRight: 400,
    menuWidth: 138, menuHeight: 72, viewportWidth: 1024, viewportHeight: 600,
  });
  assert.deepEqual(got, { top: 464, left: 262, above: true });
});

test("stage menu stays inside the viewport when neither side fully fits", () => {
  // Viewport 180 tall, menu 72: below would end at 172+72=244, above starts
  // at 148-4-72=72 (fits, so above). Use a case where above also fails:
  const got = RailScroll.computeMenuPlacement({
    buttonTop: 60, buttonBottom: 84, buttonRight: 400,
    menuWidth: 138, menuHeight: 72, viewportWidth: 1024, viewportHeight: 140,
  });
  // Below: 88..160 exceeds 140-8=132. Above: 60-4-72=-16 < 8. Clamp below
  // into [8, 140-8-72=60] -> top 60, still fully inside the viewport.
  assert.equal(got.top, 60);
  assert.ok(got.top >= 8 && got.top + 72 <= 140 - 8);
});

test("stage menu is clamped away from the right viewport edge", () => {
  const got = RailScroll.computeMenuPlacement({
    buttonTop: 100, buttonBottom: 124, buttonRight: 1020,
    menuWidth: 138, menuHeight: 72, viewportWidth: 1024, viewportHeight: 600,
  });
  assert.equal(got.left, 1024 - 8 - 138);
});
