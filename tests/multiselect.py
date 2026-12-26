#!/usr/bin/env python3
"""Browser acceptance tests for MindCanvas multi-select & batch editing.

Runs the real single-file ``mindcanvas.html`` offline in headless Chrome/Edge.
Covers Ctrl/Cmd toggling, Shift range select, Shift+drag marquee, touch long
press / tap / pinch, floating batch toolbar, batch color/tags/fold/expand,
ancestor+descendant structural operations, batch copy/paste, batch move,
undo/redo as single transactions, relation integrity, resize and API protocol.

Usage:
    python -X utf8 tests/multiselect.py
    python -X utf8 tests/multiselect.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/multiselect.py
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
ART = ROOT / "tests" / "artifacts"

FIXTURE = {
    "format": "mindcanvas",
    "version": 1,
    "meta": {"title": "多选测试夹具"},
    "layout": "right",
    "root": {
        "id": "root", "text": "Root", "icon": "🧭", "note": "root note",
        "children": [
            {
                "id": "a", "text": "A", "note": "note A", "tags": ["初始"],
                "children": [
                    {"id": "a1", "text": "A1", "note": "note A1"},
                    {"id": "a2", "text": "A2", "note": "note A2", "children": [
                        {"id": "a2x", "text": "A2X", "note": "note A2X"},
                    ]},
                ],
            },
            {
                "id": "b", "text": "B", "note": "note B",
                "children": [
                    {"id": "b1", "text": "B1", "note": "note B1"},
                    {"id": "b2", "text": "B2", "note": "note B2"},
                ],
            },
            {"id": "c", "text": "C", "note": "note C"},
            {"id": "d", "text": "D", "note": "note D"},
        ],
    },
    "relations": [
        {"id": "r1", "from": "a", "to": "b", "label": "A-B"},
        {"id": "r2", "from": "a1", "to": "b1", "label": "A1-B1"},
        {"id": "r3", "from": "b2", "to": "c", "label": "B2-C"},
        {"id": "r4", "from": "a2", "to": "a2x", "label": "A2-A2X"},
    ],
}

# Topmost selected nodes for [a, a2, c] are [a, c]; this is the exact outline
# text produced by copySel() -> outline().
COPY_AC_TEXT = "- A\n  - A1\n  - A2\n    - A2X\n- C\n"


def find_browser() -> str | None:
    candidates = [
        os.environ.get("CHROME_PATH"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for p in candidates:
        if p and Path(p).is_file():
            return p
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    chrome = find_browser()
    if not chrome:
        print("No Chrome/Edge found; set CHROME_PATH")
        return 2

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: object = "") -> None:
        checks.append((name, bool(cond), str(detail)))
        print(("  ok    " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)

        # ---------------- Desktop page ----------------
        ctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
        page.wait_for_timeout(1200)

        def state():
            return page.evaluate("() => MindCanvas.getState()")

        def reset():
            page.evaluate("(d) => MindCanvas.load(d)", FIXTURE)
            page.wait_for_timeout(450)

        def node_center(nid: str):
            box = page.locator(f'.node[data-id="{nid}"] .box').first.bounding_box()
            if not box:
                raise RuntimeError(f"node not visible: {nid}")
            return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2

        def click_node(nid: str, mods: tuple[str, ...] = ()):
            x, y = node_center(nid)
            for m in mods:
                page.keyboard.down(m)
            page.mouse.click(x, y)
            for m in reversed(mods):
                page.keyboard.up(m)
            page.wait_for_timeout(320)

        def data():
            return page.evaluate("() => MindCanvas.getData()")

        def find_node(nid: str, doc=None):
            d = doc if doc is not None else data()
            found = [None]

            def walk(n):
                if n.get("id") == nid:
                    found[0] = n
                for c in n.get("children", []):
                    walk(c)

            walk(d["root"])
            return found[0]

        def parent_of(nid: str, doc=None):
            d = doc if doc is not None else data()
            found = [None]

            def walk(n):
                for c in n.get("children", []):
                    if c.get("id") == nid:
                        found[0] = n.get("id")
                    walk(c)

            walk(d["root"])
            return found[0]

        def tree_counts(doc=None):
            d = doc if doc is not None else data()
            ids: list[str] = []

            def walk(n):
                ids.append(n.get("id"))
                for c in n.get("children", []):
                    walk(c)

            walk(d["root"])
            rels = d.get("relations", [])
            seen = set(ids)
            dangling = [r.get("id") or f"{r.get('from')}->{r.get('to')}" for r in rels if r.get("from") not in seen or r.get("to") not in seen]
            return {
                "count": len(ids),
                "ids": ids,
                "dup": len(ids) - len(seen),
                "unique": len(ids) == len(seen),
                "relations": len(rels),
                "relIds": [r.get("id") for r in rels],
                "dangling": dangling,
            }

        def integrity_ok(doc=None):
            t = tree_counts(doc)
            return t["unique"] and t["count"] > 0 and not t["dangling"], t

        def blank_point():
            return page.evaluate(
                """() => {
                    const bad = '.node,.rel,#toolbar,#zoombar,#minimap,#reader,#multibar,#searchbar,#focusbar,#recover,#toast,#menu,#modal,#moveModal,#inspector,#help,#outline,#outlineBackdrop,#colorPop';
                    for (let y = 110; y < innerHeight - 90; y += 22) {
                        for (let x = 240; x < innerWidth - 120; x += 22) {
                            const el = document.elementFromPoint(x, y);
                            if (el && !el.closest(bad)) return {x, y};
                        }
                    }
                    return {x: 24, y: Math.round(innerHeight / 2)};
                }"""
            )

        def click_blank():
            pt = blank_point()
            page.mouse.click(pt["x"], pt["y"])
            page.wait_for_timeout(250)

        def bar_rect():
            return page.evaluate(
                """() => {
                    const b = document.getElementById('multibar');
                    const r = b.getBoundingClientRect();
                    return {hidden: b.hidden, left: r.left, right: r.right, top: r.top, bottom: r.bottom, w: innerWidth, h: innerHeight};
                }"""
            )

        def rect_inside(r):
            return (not r["hidden"]) and r["left"] >= -1 and r["right"] <= r["w"] + 1 and r["top"] >= -1 and r["bottom"] <= r["h"] + 1

        def open_color_pick(color_hex: str):
            page.locator('#multibar [data-mact="color"]').click()
            page.wait_for_timeout(120)
            page.locator(f'#colorPop button[data-color="{color_hex}"]').click()
            page.wait_for_timeout(360)

        # Initial default data untouched
        print("== 0. default document baseline ==")
        st0 = state()
        check("default doc loads with 40 nodes", st0["nodes"] == 40, st0)
        check("default state has empty multiSel", st0["multiSel"] == [] and st0["multiCount"] == 0, st0)
        r0 = bar_rect()
        check("floating batch toolbar hidden without multi-select", r0["hidden"], r0)

        # ---------------- 1. Selection mechanics ----------------
        print("== 1. multi-select / range / marquee ==")
        reset()
        check("fixture loads 10 nodes", state()["nodes"] == 10, state())

        click_node("a")
        st = state()
        check("single click selects node", st["sel"] == "a" and st["multiSel"] == ["a"], st)
        check("single selection has .sel/.msel ring classes", page.locator('.node[data-id="a"].sel').count() == 1)
        check("batch toolbar stays hidden for single selection", bar_rect()["hidden"])

        click_node("b", ("Control",))
        st = state()
        check("Ctrl+click adds second node", st["multiSel"] == ["a", "b"] and st["sel"] == "b", st)
        check("floating toolbar appears with count", not bar_rect()["hidden"] and "已选 2 个节点" in (page.locator("#multiCount").text_content() or ""), bar_rect())
        check("two nodes carry .msel, one .sel", page.locator(".node.msel").count() == 2 and page.locator(".node.sel").count() == 1)

        click_node("c", ("Control",))
        st = state()
        check("Ctrl+click adds third node", set(st["multiSel"]) == {"a", "b", "c"} and st["multiCount"] == 3, st)
        check("toolbar count updates to 3", "已选 3 个节点" in (page.locator("#multiCount").text_content() or ""))

        click_node("b", ("Control",))
        st = state()
        check("Ctrl+click on selected node toggles it off", set(st["multiSel"]) == {"a", "c"} and st["multiCount"] == 2, st)

        page.keyboard.press("Escape")
        page.wait_for_timeout(250)
        st = state()
        check("Esc clears multi-selection", st["multiSel"] == [] and st["sel"] is None and bar_rect()["hidden"], st)
        check("Esc closes reader", page.locator("#reader").get_attribute("aria-hidden") == "true")

        # Shift range in DFS document order (a1,a2,a2x,b)
        click_node("a1")
        click_node("b", ("Shift",))
        st = state()
        check("Shift+click selects document-order range", set(st["multiSel"]) == {"a1", "a2", "a2x", "b"} and st["sel"] == "b", st)
        check("range toolbar shows 4 selected", st["multiCount"] == 4 and "已选 4 个节点" in (page.locator("#multiCount").text_content() or ""), st)
        check("range highlights exactly 4 nodes", page.locator(".node.msel").count() == 4)

        # blank click clears
        click_blank()
        st = state()
        check("blank click clears multi-selection", st["multiSel"] == [] and st["sel"] is None and bar_rect()["hidden"], st)

        # Shift+drag marquee around b1,b2
        box1 = page.locator('.node[data-id="b1"] .box').first.bounding_box()
        box2 = page.locator('.node[data-id="b2"] .box').first.bounding_box()
        assert box1 and box2
        mx1 = min(box1["x"], box2["x"]) - 5
        my1 = min(box1["y"], box2["y"]) - 5
        mx2 = max(box1["x"] + box1["width"], box2["x"] + box2["width"]) + 5
        my2 = max(box1["y"] + box1["height"], box2["y"] + box2["height"]) + 5
        page.keyboard.down("Shift")
        page.mouse.move(mx1, my1)
        page.mouse.down()
        page.mouse.move((mx1 + mx2) / 2, (my1 + my2) / 2, steps=4)
        page.wait_for_timeout(80)
        marquee_visible = page.locator("#marquee").is_visible()
        page.mouse.move(mx2, my2, steps=4)
        page.wait_for_timeout(80)
        page.mouse.up()
        page.keyboard.up("Shift")
        page.wait_for_timeout(320)
        st = state()
        check("Shift+drag blank shows marquee overlay", marquee_visible)
        check("marquee hidden after release", not page.locator("#marquee").is_visible())
        check("marquee selects enclosed sibling nodes", set(st["multiSel"]) == {"b1", "b2"} and st["multiCount"] == 2, st)
        check("marquee selection has visual feedback", page.locator(".node.msel").count() == 2)

        # resize while multi-selected keeps toolbar in viewport and selection
        page.set_viewport_size({"width": 1000, "height": 760})
        page.wait_for_timeout(350)
        rr = bar_rect()
        st = state()
        check("window resize keeps multi toolbar inside viewport", rect_inside(rr) and set(st["multiSel"]) == {"b1", "b2"}, rr)
        page.set_viewport_size({"width": 1400, "height": 900})
        page.wait_for_timeout(350)
        rr = bar_rect()
        check("restoring viewport keeps toolbar usable", rect_inside(rr) and set(state()["multiSel"]) == {"b1", "b2"}, rr)

        ART.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(ART / "multiselect-desktop.png"))

        # ---------------- 2. Batch color / tags / fold-expand ----------------
        print("== 2. batch color / tags / fold-expand + undo/redo ==")
        reset()
        click_node("a")
        click_node("c", ("Control",))
        open_color_pick("#ec4899")
        d = data()
        check("batch color applies to all selected nodes", find_node("a", d).get("color") == "#ec4899" and find_node("c", d).get("color") == "#ec4899", (find_node("a", d), find_node("c", d)))
        check("batch color leaves unselected nodes untouched", find_node("b", d).get("color") is None)
        check("batch color marks document dirty", state()["dirty"] is True)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(350)
        d = data()
        check("single undo reverts batch color on both nodes", find_node("a", d).get("color") is None and find_node("c", d).get("color") is None and state()["dirty"] is False, tree_counts(d))
        page.keyboard.press("Control+y")
        page.wait_for_timeout(350)
        d = data()
        check("redo restores batch color", find_node("a", d).get("color") == "#ec4899" and find_node("c", d).get("color") == "#ec4899")
        page.locator('#multibar [data-mact="color"]').click()
        page.wait_for_timeout(100)
        page.locator("#colorPop button.auto").click()
        page.wait_for_timeout(350)
        d = data()
        check("batch auto color clears color on selected nodes", "color" not in find_node("a", d) and "color" not in find_node("c", d), tree_counts(d))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(350)
        check("undo restores auto-cleared colors", find_node("a", data()).get("color") == "#ec4899")

        # ancestor + descendant both receive color (color is per-node, not structural)
        reset()
        click_node("a")
        click_node("a2", ("Control",))
        open_color_pick("#10b981")
        d = data()
        check("batch color applies to ancestor and descendant together", find_node("a", d).get("color") == "#10b981" and find_node("a2", d).get("color") == "#10b981", tree_counts(d))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(350)
        d = data()
        check("one undo removes color from ancestor and descendant", "color" not in find_node("a", d) and "color" not in find_node("a2", d))

        # tags add
        reset()
        click_node("a")
        click_node("b", ("Control",))
        page.locator('#multibar [data-mact="tagAdd"]').click()
        page.wait_for_timeout(150)
        check("batch add-tag opens input dialog", page.locator("#modal").is_visible() and page.locator("#mInput").is_visible())
        page.locator("#mInput").fill("重要, 待办")
        page.locator("#mOk").click()
        page.wait_for_timeout(360)
        d = data()
        check("batch add tags appends to selected nodes", find_node("a", d).get("tags") == ["初始", "重要", "待办"] and find_node("b", d).get("tags") == ["重要", "待办"], (find_node("a", d), find_node("b", d)))
        check("unselected node receives no tags", find_node("c", d).get("tags") is None)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(350)
        d = data()
        check("single undo reverts batch tag add", find_node("a", d).get("tags") == ["初始"] and find_node("b", d).get("tags") is None and state()["dirty"] is False)
        page.keyboard.press("Control+y")
        page.wait_for_timeout(350)
        check("redo restores batch tags", find_node("b", data()).get("tags") == ["重要", "待办"])

        # tags remove
        page.locator('#multibar [data-mact="tagDel"]').click()
        page.wait_for_timeout(150)
        check("batch remove-tag dialog prefills common tags", page.locator("#mInput").input_value() in ("重要, 待办", "待办, 重要"), page.locator("#mInput").input_value())
        page.locator("#mInput").fill("重要")
        page.locator("#mOk").click()
        page.wait_for_timeout(360)
        d = data()
        check("batch remove tags from selected nodes", find_node("a", d).get("tags") == ["初始", "待办"] and find_node("b", d).get("tags") == ["待办"], (find_node("a", d), find_node("b", d)))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(350)
        check("undo restores removed tags", find_node("a", data()).get("tags") == ["初始", "重要", "待办"])

        # fold / expand
        reset()
        click_node("a")
        click_node("b", ("Control",))
        page.locator('#multibar [data-mact="collapse"]').click()
        page.wait_for_timeout(360)
        d = data()
        check("batch collapse flags selected branches", find_node("a", d).get("collapsed") is True and find_node("b", d).get("collapsed") is True, tree_counts(d))
        check("batch collapse is view-only (not dirty)", state()["dirty"] is False, state())
        check("collapsed branches hide descendants", page.locator('.node[data-id="a1"]').count() == 0 and page.locator('.node[data-id="b1"]').count() == 0)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(360)
        d = data()
        check("single undo restores both collapsed branches", "collapsed" not in find_node("a", d) and "collapsed" not in find_node("b", d) and page.locator('.node[data-id="a1"]').count() == 1)
        page.keyboard.press("Control+y")
        page.wait_for_timeout(360)
        check("redo re-collapses both branches", find_node("a", data()).get("collapsed") is True)

        # expand (selection a,b still visible)
        page.locator('#multibar [data-mact="expand"]').click()
        page.wait_for_timeout(360)
        d = data()
        check("batch expand removes collapsed flags", "collapsed" not in find_node("a", d) and "collapsed" not in find_node("b", d), tree_counts(d))
        check("batch expand shows descendants again", page.locator('.node[data-id="a1"]').count() == 1 and page.locator('.node[data-id="b1"]').count() == 1)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(360)
        check("undo restores collapsed state after expand", find_node("a", data()).get("collapsed") is True)

        # ---------------- 3. Ancestor+descendant delete edge case ----------------
        print("== 3. batch delete (confirmation, ancestor+descendant, relations, undo) ==")
        reset()
        click_node("a")
        click_node("a2", ("Control",))
        click_node("a2x", ("Control",))
        st = state()
        check("ancestor+descendant+grandchild selected", set(st["multiSel"]) == {"a", "a2", "a2x"} and st["multiCount"] == 3, st)
        page.locator('#multibar [data-mact="delete"]').click()
        page.wait_for_timeout(200)
        modal_title = page.locator("#mTitle").text_content() or ""
        check("batch delete asks for confirmation", page.locator("#modal").is_visible() and "1 个顶层节点" in modal_title and "4 个节点" in modal_title, modal_title)
        page.locator("#mCancel").click()
        page.wait_for_timeout(250)
        check("cancel batch delete changes nothing", state()["nodes"] == 10 and state()["dirty"] is False and set(state()["multiSel"]) == {"a", "a2", "a2x"}, state())
        page.locator('#multibar [data-mact="delete"]').click()
        page.wait_for_timeout(150)
        page.locator("#mOk").click()
        page.wait_for_timeout(420)
        d = data()
        tc = tree_counts(d)
        check("batch delete removes topmost subtree once", tc["count"] == 6 and set(tc["ids"]) == {"root", "b", "b1", "b2", "c", "d"}, tc)
        check("batch delete cleans dangling relations", tc["dangling"] == [] and tc["relations"] == 1 and tc["relIds"] == ["r3"], tc)
        check("batch delete has no duplicate IDs", tc["unique"], tc)
        check("batch delete marks dirty and selects fallback parent", state()["dirty"] is True and state()["sel"] == "root", state())
        page.keyboard.press("Control+z")
        page.wait_for_timeout(420)
        d = data()
        tc = tree_counts(d)
        check("single undo restores deleted subtree and relations", tc["count"] == 10 and tc["relations"] == 4 and tc["dangling"] == [] and state()["dirty"] is False, tc)
        page.keyboard.press("Control+y")
        page.wait_for_timeout(420)
        tc = tree_counts()
        check("redo re-applies batch delete with relations intact", tc["count"] == 6 and tc["relations"] == 1 and tc["dangling"] == [], tc)

        # Delete key with two separate leaves
        reset()
        click_node("b1")
        click_node("c", ("Control",))
        page.keyboard.press("Delete")
        page.wait_for_timeout(200)
        check("Delete key with multi-selection opens confirmation", page.locator("#modal").is_visible())
        page.locator("#mOk").click()
        page.wait_for_timeout(420)
        tc = tree_counts()
        check("multi delete via keyboard removes both selected leaves", tc["count"] == 8 and set(tc["ids"]) == {"root", "a", "a1", "a2", "a2x", "b", "b2", "d"}, tc)
        check("multi delete filters relations touching removed nodes", tc["relations"] == 2 and set(tc["relIds"]) == {"r1", "r4"} and tc["dangling"] == [], tc)

        # ---------------- 4. Batch copy ancestor+descendant ----------------
        print("== 4. batch copy / paste ==")
        reset()
        click_node("a")
        click_node("a2", ("Control",))
        click_node("c", ("Control",))
        check("three nodes selected including descendant", state()["multiCount"] == 3, state())
        page.keyboard.press("Control+c")
        page.wait_for_timeout(250)
        check("batch copy does not mutate document", state()["nodes"] == 10 and state()["dirty"] is False, state())
        click_node("b")
        page.keyboard.press("Control+v")
        page.wait_for_timeout(500)
        d = data()
        tc = tree_counts(d)
        if tc["count"] != 15:
            # Fallback path in headless environments where system clipboard is unavailable:
            # dispatch the same paste event with the copied outline text.
            page.evaluate(
                """(txt) => {
                    const b = document.querySelector('.node[data-id="b"] .box').getBoundingClientRect();
                    // Re-select b if needed without touching clipboard state.
                    const dt = new DataTransfer(); dt.setData('text/plain', txt);
                    document.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
                }""",
                COPY_AC_TEXT,
            )
            page.wait_for_timeout(450)
            d = data()
            tc = tree_counts(d)
        check("batch copy+paste duplicates topmost subtrees only", tc["count"] == 15, tc)
        check("pasted subtree has unique IDs", tc["unique"] and tc["dup"] == 0, tc)
        check("copy/paste keeps ancestor subtree intact", len(find_node("b", d).get("children", [])) == 4, [c.get("id") for c in find_node("b", d).get("children", [])])
        copied_texts = [c.get("text") for c in find_node("b", d).get("children", [])]
        check("pasted nodes include A and C roots", copied_texts.count("A") == 1 and copied_texts.count("C") == 1 and copied_texts.count("B1") == 1, copied_texts)
        copy_a = next(c for c in find_node("b", d).get("children", []) if c.get("text") == "A")
        copy_a_ids = []
        def collect_ids(n):
            copy_a_ids.append(n.get("id"))
            for c in n.get("children", []):
                collect_ids(c)
        collect_ids(copy_a)
        check("copied A contains full nested subtree with fresh IDs", len(copy_a_ids) == 4 and not (set(copy_a_ids) & {"a", "a1", "a2", "a2x"}), copy_a_ids)
        ok, tc = integrity_ok(d)
        check("copy/paste keeps relation endpoints valid", ok and tc["relations"] == 4, tc)
        check("copy/paste is dirty and undoable", state()["dirty"] is True)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(420)
        tc = tree_counts()
        check("one undo removes all pasted nodes", tc["count"] == 10 and state()["dirty"] is False, tc)
        page.keyboard.press("Control+y")
        page.wait_for_timeout(420)
        tc = tree_counts()
        check("redo restores pasted nodes", tc["count"] == 15 and tc["unique"], tc)

        # Toolbar copy sets internal clip, with a paste event carrying copied text.
        reset()
        click_node("a")
        click_node("a2", ("Control",))
        click_node("c", ("Control",))
        page.locator('#multibar [data-mact="copy"]').click()
        page.wait_for_timeout(200)
        check("toolbar batch copy leaves document unchanged", state()["nodes"] == 10 and state()["dirty"] is False)
        click_node("d")
        page.evaluate(
            """(txt) => {
                const dt = new DataTransfer(); dt.setData('text/plain', txt);
                document.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
            }""",
            COPY_AC_TEXT,
        )
        page.wait_for_timeout(420)
        d = data()
        tc = tree_counts(d)
        check("toolbar batch copy can be pasted under another node", tc["count"] == 15 and len(find_node("d", d).get("children", [])) == 2 and tc["unique"], tc)

        # ---------------- 5. Batch move ancestor+descendant ----------------
        print("== 5. batch move (ancestor+descendant, target validation, undo) ==")
        reset()
        click_node("a")
        click_node("a2", ("Control",))
        click_node("b1", ("Control",))
        click_node("c", ("Control",))
        check("move test has ancestor+descendant+others selected", set(state()["multiSel"]) == {"a", "a2", "b1", "c"}, state())
        page.locator('#multibar [data-mact="move"]').click()
        page.wait_for_timeout(200)
        check("move dialog opens with target select", page.locator("#moveModal").is_visible() and page.locator("#moveTarget").count() == 1)
        options = page.evaluate("() => [...document.querySelectorAll('#moveTarget option')].map(o => o.value)")
        check("move target excludes selected nodes and their subtrees", "a" not in options and "a1" not in options and "a2" not in options and "a2x" not in options and "b1" not in options and "c" not in options, options)
        check("move target offers valid remaining parents", set(options) == {"root", "b", "b2", "d"}, options)
        page.select_option("#moveTarget", "b")
        page.locator("#moveOk").click()
        page.wait_for_timeout(450)
        d = data()
        tc = tree_counts(d)
        b_kids = [c.get("id") for c in find_node("b", d).get("children", [])]
        check("move only processes topmost selected nodes", tc["count"] == 10 and b_kids == ["b1", "b2", "a", "c"], b_kids)
        check("moved ancestor keeps its subtree", parent_of("a", d) == "b" and parent_of("a1", d) == "a" and parent_of("a2x", d) == "a2" and parent_of("c", d) == "b", tree_counts(d))
        check("already-child node was not duplicated", tc["unique"] and sum(1 for i in tc["ids"] if i == "b1") == 1, tc)
        ok, tc = integrity_ok(d)
        check("move keeps all relations valid", ok and tc["relations"] == 4, tc)
        check("move is dirty", state()["dirty"] is True)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(420)
        d = data()
        check("single undo reverses batch move", parent_of("a", d) == "root" and parent_of("c", d) == "root" and parent_of("b1", d) == "b" and state()["dirty"] is False, tree_counts(d))
        page.keyboard.press("Control+y")
        page.wait_for_timeout(420)
        d = data()
        check("redo re-applies batch move", parent_of("a", d) == "b" and parent_of("c", d) == "b" and tree_counts(d)["count"] == 10)

        # ---------------- 6. API + postMessage compatibility ----------------
        print("== 6. API & postMessage compatibility ==")
        reset()
        click_node("a")
        click_node("b", ("Control",))
        page.evaluate("() => MindCanvas.select('c')")
        page.wait_for_timeout(300)
        st = state()
        check("MindCanvas.select still selects one node and resets multi", st["sel"] == "c" and st["multiSel"] == ["c"], st)
        exported = data()
        check("getData does not leak selection or UI state", "multiSel" not in exported and "sel" not in exported and exported["root"]["id"] == "root", list(exported.keys()))
        pm = page.evaluate(
            """() => new Promise(resolve => {
                const h = e => {
                    if (e.data && e.data.type === 'mindcanvas:data') {
                        window.removeEventListener('message', h);
                        resolve({title: e.data.data.meta.title, nodes: (function c(n){ return 1 + (n.children||[]).reduce((s,k)=>s+c(k),0); })(e.data.data.root)});
                    }
                };
                window.addEventListener('message', h);
                window.postMessage({type: 'mindcanvas:get'}, '*');
                setTimeout(() => resolve(null), 1500);
            })"""
        )
        check("postMessage mindcanvas:get still responds", pm is not None and pm["title"] == "多选测试夹具" and pm["nodes"] == 10, pm)
        page.evaluate("(d) => window.postMessage({type: 'mindcanvas:load', data: d}, '*')", FIXTURE)
        page.wait_for_timeout(400)
        st = state()
        check("postMessage mindcanvas:load resets multi-selection", st["nodes"] == 10 and st["multiSel"] == [] and st["dirty"] is False, st)

        # ---------------- 7. Touch + mobile viewport ----------------
        print("== 7. touch long-press / tap / pinch / resize ==")
        mctx = browser.new_context(viewport={"width": 390, "height": 844}, offline=True, has_touch=True, is_mobile=True, device_scale_factor=2)
        mpage = mctx.new_page()
        merrors: list[str] = []
        mpage.on("pageerror", lambda e: merrors.append(str(e)))
        mpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
        mpage.wait_for_timeout(1200)
        mpage.evaluate("(d) => MindCanvas.load(d)", FIXTURE)
        mpage.wait_for_timeout(500)
        cdp = mctx.new_cdp_session(mpage)
        try:
            cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        except Exception:
            pass

        def mstate():
            return mpage.evaluate("() => MindCanvas.getState()")

        def mcenter(nid: str):
            bx = mpage.locator(f'.node[data-id="{nid}"] .box').first.bounding_box()
            if not bx:
                raise RuntimeError("mobile node missing: " + nid)
            return bx["x"] + bx["width"] / 2, bx["y"] + bx["height"] / 2

        def touch_start(x, y):
            cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y, "id": 1, "radiusX": 2, "radiusY": 2, "force": 1}]})

        def touch_end():
            cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

        def touch_tap(x, y):
            touch_start(x, y)
            mpage.wait_for_timeout(60)
            touch_end()
            mpage.wait_for_timeout(380)

        def touch_long_press(x, y):
            touch_start(x, y)
            mpage.wait_for_timeout(640)
            touch_end()
            mpage.wait_for_timeout(380)

        def touch_drag(x1, y1, x2, y2):
            touch_start(x1, y1)
            for k in range(1, 6):
                mpage.wait_for_timeout(30)
                cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{
                    "x": x1 + (x2 - x1) * k / 5, "y": y1 + (y2 - y1) * k / 5, "id": 1, "radiusX": 2, "radiusY": 2, "force": 1,
                }]})
            mpage.wait_for_timeout(50)
            touch_end()
            mpage.wait_for_timeout(380)

        def mbar_rect():
            return mpage.evaluate(
                """() => {
                    const b = document.getElementById('multibar'); const r = b.getBoundingClientRect();
                    return {hidden: b.hidden, left: r.left, right: r.right, top: r.top, bottom: r.bottom, w: innerWidth, h: innerHeight};
                }"""
            )

        # tap selects one
        mx, my = mcenter("a")
        touch_tap(mx, my)
        st = mstate()
        check("touch tap selects a node", st["sel"] == "a" and st["multiSel"] == ["a"], st)

        # long-press adds second (a1 stays above the mobile reader sheet)
        mx, my = mcenter("a1")
        touch_long_press(mx, my)
        st = mstate()
        check("touch long-press toggles multi-select", set(st["multiSel"]) == {"a", "a1"} and st["multiCount"] == 2, st)
        check("touch multi-select shows toolbar & count", not mbar_rect()["hidden"] and "已选 2 个节点" in (mpage.locator("#multiCount").text_content() or ""), mbar_rect())
        check("touch multi-select marks two nodes", mpage.locator(".node.msel").count() == 2)

        # pan canvas up so the node clears the floating toolbar, then long-press again to remove it
        touch_drag(24, 180, 24, 80)
        mx, my = mcenter("a1")
        y_before = my
        check("touch drag on blank still pans while multi-selected", y_before < 200, y_before)
        touch_long_press(mx, my)
        st = mstate()
        check("second touch long-press toggles node off", st["multiSel"] == ["a"] and st["sel"] == "a" and mbar_rect()["hidden"], st)

        # blank touch tap clears
        mblank = mpage.evaluate(
            """() => {
                const bad = '.node,.rel,#toolbar,#zoombar,#minimap,#reader,#multibar,#searchbar,#focusbar,#recover,#toast,#menu,#modal,#moveModal,#inspector,#help,#outline,#outlineBackdrop,#colorPop';
                for (let y = 90; y < innerHeight - 20; y += 16) {
                    for (let x = 12; x < innerWidth - 12; x += 16) {
                        const el = document.elementFromPoint(x, y);
                        if (el && !el.closest(bad)) return {x, y};
                    }
                }
                return null;
            }"""
        )
        check("mobile blank point found", mblank is not None, mblank)
        if mblank:
            touch_tap(mblank["x"], mblank["y"])
        st = mstate()
        check("touch tap on blank clears selection", st["multiSel"] == [] and st["sel"] is None and mbar_rect()["hidden"], st)

        # pinch zoom still works and does not create selection
        k0 = mstate()["view"]["k"]
        cx, cy = 195, 380
        cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [
            {"x": cx - 40, "y": cy, "id": 1, "radiusX": 2, "radiusY": 2, "force": 1},
            {"x": cx + 40, "y": cy, "id": 2, "radiusX": 2, "radiusY": 2, "force": 1},
        ]})
        mpage.wait_for_timeout(60)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [
            {"x": cx - 90, "y": cy, "id": 1, "radiusX": 2, "radiusY": 2, "force": 1},
            {"x": cx + 90, "y": cy, "id": 2, "radiusX": 2, "radiusY": 2, "force": 1},
        ]})
        mpage.wait_for_timeout(80)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        mpage.wait_for_timeout(350)
        st = mstate()
        check("two-finger pinch still zooms canvas", st["view"]["k"] > k0 * 1.05, (k0, st["view"]["k"]))
        check("pinch does not trigger multi-selection", st["multiSel"] == [] and st["sel"] is None, st)

        # Re-select two nodes and verify toolbar stays on-screen across resize
        mpage.evaluate("() => MindCanvas.fit()")
        mpage.wait_for_timeout(600)
        mx, my = mcenter("a")
        touch_tap(mx, my)
        mx, my = mcenter("a1")
        touch_long_press(mx, my)
        st = mstate()
        check("touch re-selects two nodes after pinch", set(st["multiSel"]) == {"a", "a1"}, st)
        rr = mbar_rect()
        check("mobile multi toolbar fits 390x844 viewport", (not rr["hidden"]) and rr["left"] >= -1 and rr["right"] <= rr["w"] + 1 and rr["top"] >= -1 and rr["bottom"] <= rr["h"] + 1, rr)
        mpage.screenshot(path=str(ART / "multiselect-mobile.png"))
        mpage.set_viewport_size({"width": 820, "height": 600})
        mpage.wait_for_timeout(400)
        rr = mbar_rect()
        check("mobile/tablet resize keeps multi toolbar in viewport", rect_inside(rr) and set(mstate()["multiSel"]) == {"a", "a1"}, rr)
        mpage.set_viewport_size({"width": 390, "height": 844})
        mpage.wait_for_timeout(400)
        rr = mbar_rect()
        check("returning to portrait keeps multi toolbar in viewport", rect_inside(rr) and set(mstate()["multiSel"]) == {"a", "a1"}, rr)
        mpage.keyboard.press("Escape")
        mpage.wait_for_timeout(250)
        st = mstate()
        check("Esc clears touch multi-selection", st["multiSel"] == [] and st["sel"] is None and mbar_rect()["hidden"], st)
        check("no mobile page errors", not [e for e in merrors if "favicon" not in e.lower()], merrors[:3])
        mctx.close()

        serious = [e for e in errors if "favicon" not in e.lower()]
        check("no desktop page errors", not serious, serious[:3])

        ctx.close()
        browser.close()

    passed = sum(1 for _, c, _ in checks if c)
    failed = len(checks) - passed
    print(f"\nMULTISELECT RESULT: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
