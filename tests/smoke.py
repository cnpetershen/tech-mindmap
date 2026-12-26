#!/usr/bin/env python3
"""Browser smoke test for the default tech-mindmap document.

Launches the real ``mindcanvas.html`` in headless Chrome/Edge (offline context)
and verifies the default dataset loads, renders, navigates and exports.

Usage:
    python -X utf8 tests/smoke.py
    python -X utf8 tests/smoke.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/smoke.py

Exit code 0 means every check passed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
ART = ROOT / "tests" / "artifacts"
EXPECTED_NODES = 40
EXPECTED_TOP = 9
TITLE_KEY = "可观测性工程实践"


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
        context = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
        page.wait_for_timeout(1200)

        state = page.evaluate(
            """() => {
                const data = MindCanvas.getData();
                const nodes = [];
                (function walk(n){ nodes.push(n); (n.children || []).forEach(walk); })(data.root);
                const st = MindCanvas.getState();
                return {
                    title: document.title,
                    version: MindCanvas.version,
                    nodes: nodes.length,
                    top: data.root.children.length,
                    dataTitle: data.meta.title,
                    dirty: st.dirty,
                    sel: st.sel,
                    domNodes: document.querySelectorAll('.node').length,
                    domNotes: document.querySelectorAll('.note-fo').length,
                    katex: window.katex ? window.katex.version : null,
                    readerOpen: !document.getElementById('reader').classList.contains('hidden'),
                };
            }"""
        )
        print(json.dumps(state, ensure_ascii=False))

        check("offline load succeeds with KaTeX 0.16.11", state["katex"] == "0.16.11", state["katex"])
        check("title reflects new default document", TITLE_KEY in state["title"], state["title"])
        check("MindCanvas v2 API loaded", state["version"] == "2.0", state["version"])
        check("dataset has 40 nodes / 9 top-level chapters", state["nodes"] == EXPECTED_NODES and state["top"] == EXPECTED_TOP, (state["nodes"], state["top"]))
        check("smart view paints root + 9 chapters", state["domNodes"] == 10, state["domNodes"])
        check("smart view collapses all notes", state["domNotes"] == 0, state["domNotes"])
        check("document starts clean without selection", state["dirty"] is False and state["sel"] is None, (state["dirty"], state["sel"]))

        # Real mouse click on chapter §2 (avoid pan; use its bounding box center).
        box = page.locator('.node[data-id="s2"] .box').bounding_box()
        check("chapter §2 is visible", box is not None)
        if box:
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.wait_for_timeout(120)
            # Wait for the slide-in transition to finish so rdBody.innerText is
            # measurable (visibility transitions to visible at the end).
            page.wait_for_function("() => getComputedStyle(document.getElementById('rdBody')).visibility === 'visible'", timeout=3000)
        after_click = page.evaluate(
            """() => ({
                sel: MindCanvas.getState().sel,
                readerOpen: !document.getElementById('reader').classList.contains('hidden'),
                rdTitle: document.getElementById('rdTitle').textContent,
                bodyLen: document.getElementById('rdBody').innerText.length,
                dirty: MindCanvas.getState().dirty,
            })"""
        )
        print(json.dumps(after_click, ensure_ascii=False))
        check("clicking §2 selects it and opens reader", after_click["sel"] == "s2" and after_click["readerOpen"], after_click)
        check("reader shows §2 chapter content", "§2" in after_click["rdTitle"] and after_click["bodyLen"] > 50, after_click)
        check("selection does not dirty document", after_click["dirty"] is False, after_click)

        # Expand §2 through its real toggle control (close reader first).
        page.keyboard.press("Escape")
        page.wait_for_timeout(250)
        page.locator('.node[data-id="s2"] .toggle').click(force=True)
        page.wait_for_timeout(500)
        dom_after_expand = page.evaluate("() => document.querySelectorAll('.node').length")
        check("expanding §2 reveals its children", dom_after_expand > 10, dom_after_expand)

        # Navigate to a child via API.
        page.evaluate("() => MindCanvas.select('s2-2')")
        page.wait_for_timeout(500)
        child = page.evaluate(
            """() => ({
                sel: MindCanvas.getState().sel,
                rdTitle: document.getElementById('rdTitle').textContent,
                body: document.getElementById('rdBody').innerText.slice(0, 120),
                dirty: MindCanvas.getState().dirty,
            })"""
        )
        print(json.dumps(child, ensure_ascii=False))
        check("API select navigates to golden-signal child", child["sel"] == "s2-2" and "黄金信号" in child["rdTitle"], child)
        check("child note renders", len(child["body"]) > 20 and child["dirty"] is False, child)

        # Search.
        page.keyboard.press("Control+f")
        page.wait_for_timeout(300)
        search_visible = page.locator("#searchbar").is_visible()
        page.locator("#sInput").fill("黄金信号")
        page.wait_for_timeout(500)
        scount = page.locator("#sCount").text_content() or ""
        print("search count:", scount)
        check("Ctrl+F opens search and finds 黄金信号", search_visible and scount not in ("", "0/0") and not scount.startswith("0/"), scount)
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)

        # Data API round trip + exports.
        exported = page.evaluate("() => MindCanvas.getData()")
        nodes_out: list[dict] = []

        def walk(n: dict) -> None:
            nodes_out.append(n)
            for c in n.get("children", []):
                walk(c)

        walk(exported["root"])
        check("exported data round-trips 40 nodes", len(nodes_out) == EXPECTED_NODES, len(nodes_out))
        check("exported meta.title preserved", exported.get("meta", {}).get("title", "").startswith(TITLE_KEY), exported.get("meta", {}).get("title", ""))
        opml = page.evaluate("() => MindCanvas.toOpml()")
        check("OPML export contains 40 outlines", opml.count("<outline ") == EXPECTED_NODES, opml.count("<outline "))
        md = page.evaluate("() => MindCanvas.toMarkdownFull()")
        check("Markdown full export contains root title", TITLE_KEY in md, "")

        serious = [e for e in errors if "favicon" not in e.lower()]
        check("no page errors", not serious, serious[:3])

        ART.mkdir(parents=True, exist_ok=True)
        shot = ART / "smoke-desktop.png"
        page.screenshot(path=str(shot))
        print(f"screenshot: {shot}")

        context.close()
        browser.close()

    passed = sum(1 for _, c, _ in checks if c)
    failed = len(checks) - passed
    print(f"\nSMOKE RESULT: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
