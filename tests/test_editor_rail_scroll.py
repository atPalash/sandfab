"""DOM/CSS contract tests for the scrollable stages rail in the editor.

Seam: the served static assets (``styles.css``, ``app.js`` markup/behaviour
wiring, ``index.html`` script order). There is no browser harness in this
repo, so the observable contract is the structure and CSS that produce the
accepted behaviour in grill/intent.md: pinned rail header, independent rail
scroll box filling the viewport, scroll position preserved across
re-renders, minimum reveal for a new selection, an unclipped stage menu,
and no inner scroll box at narrow widths.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "sandfab/static/styles.css").read_text()
JS = (ROOT / "sandfab/static/app.js").read_text()
HTML = (ROOT / "sandfab/static/index.html").read_text()


def _without_media(css):
    out, i = [], 0
    while True:
        at = css.find("@media", i)
        if at == -1:
            out.append(css[i:])
            return "".join(out)
        out.append(css[i:at])
        depth, j = 0, css.index("{", at)
        while True:
            if css[j] == "{":
                depth += 1
            elif css[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        i = j + 1


def css_rule(selector):
    """Return the declaration body of the base (non-@media) rule."""
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", _without_media(CSS))
    assert m, f"no CSS rule for {selector}"
    return m.group(1)


def js_segment(start_marker, end_marker):
    start = JS.index(start_marker)
    end = JS.index(end_marker, start)
    return JS[start:end]


class RailStructureTest(unittest.TestCase):
    def test_rail_header_is_outside_the_scrolling_list(self):
        rail = JS[JS.index('<aside class="ed-rail"'):]
        rail = rail[:rail.index("</aside>")]
        header_at = rail.index("Stages (top")
        add_stage_at = rail.index('id="ed-add-stage"')
        list_at = rail.index('class="ed-rail-list"')
        stages_at = rail.index("${stagesHtml}")
        self.assertLess(header_at, list_at)
        self.assertLess(add_stage_at, list_at)
        self.assertLess(list_at, stages_at)
        # The list closes after the stages, still inside the rail.
        self.assertLess(stages_at, rail.index("</div>", stages_at))

    def test_index_loads_rail_scroll_before_app(self):
        self.assertLess(
            HTML.index("rail-scroll.js"), HTML.index("/static/app.js")
        )


class RailCssTest(unittest.TestCase):
    def test_stage_list_is_the_scroll_container(self):
        body = css_rule(".ed-rail-list")
        self.assertRegex(body, r"overflow-y:\s*auto")
        self.assertRegex(body, r"min-height:\s*0")

    def test_rail_sticks_and_fills_viewport_height(self):
        body = css_rule(".ed-rail")
        self.assertRegex(body, r"position:\s*sticky")
        self.assertRegex(body, r"top:\s*0")
        self.assertRegex(body, r"max-height:\s*100vh")
        self.assertRegex(body, r"align-self:\s*start")

    def test_narrow_layout_drops_the_inner_scroll_box(self):
        # Overrides must live in a 720px block after the base rail rules,
        # or the base rules win the cascade at equal specificity.
        blocks = []
        for m in re.finditer(r"@media \(max-width: 720px\)", CSS):
            blocks.append(CSS[m.start():CSS.index("\n}\n", m.start())])
        block = "\n".join(blocks)
        base_at = CSS.index(".ed-rail {")
        self.assertLess(base_at, CSS.index(".ed-rail {", CSS.index("@media (max-width: 720px)", base_at)))
        self.assertRegex(block, r"\.ed-rail\s*\{[^}]*position:\s*static")
        self.assertRegex(block, r"\.ed-rail\s*\{[^}]*max-height:\s*none")
        self.assertRegex(block, r"\.ed-rail-list\s*\{[^}]*overflow:\s*visible")

    def test_native_scrollbar_is_not_hidden(self):
        self.assertNotRegex(CSS, r"\.ed-rail-list[^}]*scrollbar-width:\s*none")
        self.assertNotRegex(
            CSS, r"\.ed-rail-list::-webkit-scrollbar\s*\{[^}]*display:\s*none"
        )
        self.assertNotIn("::-webkit-scrollbar", CSS)


class ScrollPreservationTest(unittest.TestCase):
    def test_render_captures_scroll_before_replacing_dom_and_restores_after(self):
        render = js_segment("function render() {", "// -- Event delegation")
        capture_at = render.index("railScrollTop")
        replace_at = render.index("appEl.innerHTML")
        restore_at = render.index("railScrollTop", replace_at)
        self.assertLess(capture_at, replace_at)
        self.assertLess(replace_at, restore_at)
        self.assertIn("RailScroll.revealScrollTop", render)
        self.assertIn("RailScroll.clampScrollTop", render)

    def test_reveal_never_scrolls_the_page(self):
        self.assertNotIn("scrollIntoView", JS)

    def test_scroll_position_is_view_state_not_pipeline_data(self):
        payload = js_segment(
            "function buildEditorPayload() {", "async function saveEditor()"
        )
        self.assertNotIn("railScrollTop", payload)
        self.assertNotIn("railRevealPending", payload)

    def test_new_pipeline_editor_state_initialises_rail_fields(self):
        seg = js_segment("function initNewEditor() {", "function inputsToText")
        self.assertIn("railScrollTop: 0", seg)
        self.assertIn("railRevealPending: false", seg)

    def test_reveal_falls_back_to_the_stage_card_without_a_matching_job(self):
        render = js_segment("function render() {", "// -- Event delegation")
        self.assertIn("data-stage-card", render)

    def test_rail_scroll_is_tracked_as_the_user_scrolls(self):
        self.assertRegex(
            JS, r"addEventListener\(\"scroll\"[^)]*ed-rail-list|"
                r"closest\(\"\.ed-rail-list\"\)",
        )


class RevealTriggerTest(unittest.TestCase):
    def test_adding_a_stage_reveals_the_new_selection(self):
        seg = js_segment('t.id === "ed-add-stage"', "t.dataset.addJob")
        self.assertIn("railRevealPending = true", seg)

    def test_adding_a_job_reveals_the_new_selection(self):
        seg = js_segment("t.dataset.addJob", "t.dataset.stageUp")
        self.assertIn("railRevealPending = true", seg)

    def test_moving_a_stage_reveals_the_new_selection(self):
        seg = js_segment("t.dataset.stageUp", "t.dataset.stageMenu")
        self.assertIn("railRevealPending = true", seg)

    def test_moving_a_job_via_stage_dropdown_reveals_the_new_selection(self):
        seg = js_segment(
            "function syncSelectedJobFromForm() {",
            "function buildEditorPayload()",
        )
        self.assertIn("railRevealPending = true", seg)

    def test_selecting_a_visible_job_preserves_position(self):
        seg = js_segment("t.dataset.selectJob", 't.id === "ed-add-stage"')
        self.assertNotIn("railRevealPending = true", seg)

    def test_apply_changes_preserves_position(self):
        seg = js_segment('t.id === "ed-apply-job"', 'appEl.addEventListener("input"')
        self.assertNotIn("railRevealPending = true", seg)

    def test_stage_menu_toggle_preserves_position(self):
        seg = js_segment("t.dataset.stageMenu", "t.dataset.stageRename")
        self.assertNotIn("railRevealPending = true", seg)


class StageMenuTest(unittest.TestCase):
    def test_open_stage_menu_is_positioned_fixed_inside_the_viewport(self):
        seg = js_segment(
            "function positionOpenStageMenu()", "function render() {"
        )
        self.assertIn("RailScroll.computeMenuPlacement", seg)
        self.assertIn('"fixed"', seg)


if __name__ == "__main__":
    unittest.main()
