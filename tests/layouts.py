#!/usr/bin/env python3
"""Browser acceptance tests for MindCanvas layouts (right / mindmap / org / logic / fishbone / timeline).

Runs the real single-file ``mindcanvas.html`` offline in headless Chrome/Edge.
Covers the layout picker UI, all 6 layouts switching + auto-fit + data integrity,
structural semantics (org tiers/elbows, logic aligned columns/bus, fishbone
spine/bones/causes, timeline axis/time pills/details), collapse/expand & deep
nodes, focus mode, undo/redo, inline edit & inspector time label, drag & drop
reorder/reparent with indicator orientation, keyboard navigation, a 253-node
stress map, SVG/PNG/HTML export + offline reopen, old-JSON fallback & data
preservation, smart initial view, and mobile picker/fit.

Usage:
    python -X utf8 tests/layouts.py
    python -X utf8 tests/layouts.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/layouts.py
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
ART = ROOT / "tests" / "artifacts"
CANON = ROOT / "tech-mindmap.mindmap.json"

LAYOUT_ORDER = ["right", "mindmap", "org", "logic", "fishbone", "timeline"]
NEW_LAYOUTS = ["org", "logic", "fishbone", "timeline"]
SHORT = {"right": "向右图", "mindmap": "思维导图", "org": "组织图", "logic": "逻辑树", "fishbone": "鱼骨图", "timeline": "时间轴"}
LABEL = {"right": "向右逻辑图", "mindmap": "双向思维导图", "org": "组织结构图", "logic": "逻辑树", "fishbone": "鱼骨图", "timeline": "时间轴"}

DEEP_FIXTURE = {
    "format": "mindcanvas",
    "version": 1,
    "meta": {"title": "布局验收夹具", "author": "MindCanvas Tests"},
    "layout": "right",
    "root": {
        "id": "root",
        "text": "中心问题\n服务稳定性",
        "icon": "🧭",
        "note": "根备注：**目标**",
        "children": [
            {
                "id": "a", "text": "A 战略规划", "time": "2024 Q1", "side": "top", "icon": "🎯",
                "children": [
                    {
                        "id": "a1", "text": "A1 目标分解", "tags": ["重点", "年度"],
                        "children": [
                            {
                                "id": "a1x", "text": "A1X 数据底座", "note": "备注：采集与治理",
                                "link": "https://example.com/a1x", "color": "#0ea5e9",
                                "owner": "张三", "customField": {"level": [1, 2]},
                                "children": [
                                    {"id": "a1x1", "text": "A1X1 细项一"},
                                ],
                            },
                            {"id": "a1y", "text": "A1Y 次级原因"},
                        ],
                    },
                    {"id": "a2", "text": "A2 资源配置"},
                    {"id": "a3", "text": "A3 组织保障"},
                ],
            },
            {
                "id": "b", "text": "B 技术攻关", "time": "2024 Q2",
                "children": [
                    {"id": "b1", "text": "B1 数据平台", "children": [
                        {"id": "b1x", "text": "B1X 数据采集"},
                        {"id": "b1y", "text": "B1Y 数据治理"},
                    ]},
                    {"id": "b2", "text": "B2 模型训练"},
                ],
            },
            {
                "id": "c", "text": "C 场景落地",
                "children": [
                    {"id": "c1", "text": "C1 试点验证"},
                    {"id": "c2", "text": "C2 规模推广"},
                ],
            },
            {"id": "d", "text": "D 生态建设"},
            {
                "id": "e", "text": "E 人才培养", "time": "2025",
                "children": [
                    {"id": "e1", "text": "E1 课程体系"},
                ],
            },
        ],
    },
    "relations": [
        {"id": "r1", "from": "a1", "to": "b1", "label": "协同"},
        {"id": "r2", "from": "c2", "to": "e1", "label": "支撑"},
        {"id": "r3", "from": "a1x", "to": "a1y", "label": "依赖"},
    ],
}


def fixture_with_layout(layout: str) -> dict:
    d = copy.deepcopy(DEEP_FIXTURE)
    d["layout"] = layout
    return d


def make_large_fixture() -> tuple[dict, int]:
    """253 nodes: root + 9 chapters + 45 sections + 135 items + 63 sub-items, 6 relations."""
    root = {"id": "root", "text": "大型制造企业数字化转型全景图（253 节点压力测试）", "children": []}
    n = 1
    extra = 63
    for i in range(9):
        ch = {"id": f"c{i}", "text": f"第{i + 1}章 战略领域 {i + 1}", "children": []}
        root["children"].append(ch)
        n += 1
        for j in range(5):
            sec = {"id": f"c{i}s{j}", "text": f"小节 {i + 1}.{j + 1} 关键任务", "children": []}
            ch["children"].append(sec)
            n += 1
            for k in range(3):
                it = {"id": f"c{i}s{j}i{k}", "text": f"要点 {i + 1}.{j + 1}.{k + 1} 落地举措", "children": []}
                sec["children"].append(it)
                n += 1
                if extra > 0:
                    it["children"].append({"id": f"c{i}s{j}i{k}x", "text": f"细项 {i + 1}.{j + 1}.{k + 1} 执行说明", "children": []})
                    n += 1
                    extra -= 1
    rels = [{"id": f"r{t}", "from": f"c{t}s0i0", "to": f"c{t + 1}s1i1", "label": f"关联{t + 1}"} for t in range(6)]
    d = {"format": "mindcanvas", "version": 1, "meta": {"title": "大型压力测试导图"}, "layout": "right", "root": root, "relations": rels}
    return d, n


def depth_map(fixture: dict) -> dict[str, int]:
    out: dict[str, int] = {}

    def walk(n: dict, d: int) -> None:
        out[n["id"]] = d
        for c in n.get("children") or []:
            walk(c, d + 1)

    walk(fixture["root"], 0)
    return out


def preorder_ids(fixture: dict, skip_root: bool = False) -> list[str]:
    out: list[str] = []

    def walk(n: dict) -> None:
        out.append(n["id"])
        for c in n.get("children") or []:
            walk(c)

    walk(fixture["root"])
    return out[1:] if skip_root else out


def subtree_ids(fixture: dict, nid: str) -> list[str]:
    def find(n: dict) -> dict | None:
        if n["id"] == nid:
            return n
        for c in n.get("children") or []:
            r = find(c)
            if r:
                return r
        return None

    hit = find(fixture["root"])
    if not hit:
        return []
    out: list[str] = []

    def walk(n: dict) -> None:
        out.append(n["id"])
        for c in n.get("children") or []:
            walk(c)

    walk(hit)
    return out


def parent_map(fixture: dict) -> dict[str, str | None]:
    out: dict[str, str | None] = {}

    def walk(n: dict, p: str | None) -> None:
        out[n["id"]] = p
        for c in n.get("children") or []:
            walk(c, n["id"])

    walk(fixture["root"], None)
    return out


def compare_tree(src: dict, exp: dict) -> tuple[bool, str]:
    """Every key on source nodes must survive in exported nodes (children default [])."""
    for k in src:
        if k == "children":
            continue
        if k not in exp:
            return False, f"key {k!r} lost on node {src.get('id')}"
        if src[k] != exp[k]:
            return False, f"key {k!r} changed on node {src.get('id')}: {src[k]!r} -> {exp[k]!r}"
    for k in exp:
        if k == "children" or k in src:
            continue
        return False, f"unexpected key {k!r} added on node {src.get('id')}"
    sc, ec = src.get("children") or [], exp.get("children") or []
    if len(sc) != len(ec):
        return False, f"children count {len(sc)} != {len(ec)} on node {src.get('id')}"
    for a, b in zip(sc, ec):
        ok, msg = compare_tree(a, b)
        if not ok:
            return False, msg
    return True, ""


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


GEO_JS = r"""() => {
  const nodes = [...document.querySelectorAll('#nodes .node')].map(g => {
    const m = /translate\(([-\d.]+),([-\d.]+)\)/.exec(g.getAttribute('transform') || '');
    const b = g.querySelector('.box');
    const r = b.getBoundingClientRect();
    return {id: g.dataset.id, cls: g.getAttribute('class') || '', x: m ? +m[1] : NaN, y: m ? +m[2] : NaN,
            w: +b.getAttribute('width'), h: +b.getAttribute('height'),
            cr: [r.left, r.top, r.right, r.bottom]};
  });
  const edges = [...document.querySelectorAll('#edges path.edge')].map(p => ({cls: p.getAttribute('class') || '', d: p.getAttribute('d') || '', stroke: p.getAttribute('stroke') || ''}));
  return {layout: MindCanvas.getState().layout, svgLayout: document.getElementById('svg').dataset.layout, nodes, edges,
          view: MindCanvas.getState().view, vw: innerWidth, vh: innerHeight,
          toggles: document.querySelectorAll('#nodes .toggle').length,
          rels: document.querySelectorAll('#rels .rel').length,
          notes: document.querySelectorAll('#nodes .md-note').length,
          tags: document.querySelectorAll('#nodes .tag').length,
          icons: document.querySelectorAll('#nodes .icon').length,
          linkBadges: document.querySelectorAll('#nodes .badge.link').length,
          pills: [...document.querySelectorAll('#nodes .tl-pill')].map((p, idx) => {
            const g = p.closest('.node');
            const m = /translate\(([-\d.]+),([-\d.]+)\)/.exec(g.getAttribute('transform') || '');
            return {id: g.dataset.id, x: +p.getAttribute('x'), y: +p.getAttribute('y'), w: +p.getAttribute('width'), h: +p.getAttribute('height'),
                    nx: m ? +m[1] : NaN, ny: m ? +m[2] : NaN};
          }),
          pillTexts: [...document.querySelectorAll('#nodes .tl-time')].map(e => e.textContent),
          stems: [...document.querySelectorAll('#nodes .tl-stem')].map(s => ({id: s.closest('.node').dataset.id, x1: +s.getAttribute('x1'), y1: +s.getAttribute('y1'), x2: +s.getAttribute('x2'), y2: +s.getAttribute('y2')}))};
}"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    chrome = find_browser()
    if not chrome:
        print("No Chrome/Edge found; set CHROME_PATH")
        return 2

    ART.mkdir(parents=True, exist_ok=True)
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, cond: object, detail: object = "") -> bool:
        ok = bool(cond)
        checks.append((name, ok, str(detail)))
        print(("  ok    " if ok else "  FAIL  ") + name + (f"  [{detail}]" if detail != "" and not ok else ""))
        return ok

    def section(title: str) -> None:
        print(f"== {title} ==")

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)

        # =====================================================================
        ctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True, accept_downloads=True)
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
        page.wait_for_timeout(900)

        def state():
            return page.evaluate("() => MindCanvas.getState()")

        def data():
            return page.evaluate("() => MindCanvas.getData()")

        def geo():
            return page.evaluate(GEO_JS)

        def load(doc, wait: int = 160):
            page.evaluate("(d) => MindCanvas.load(d)", doc)
            if wait:
                page.wait_for_timeout(wait)

        def set_layout(name: str, wait: int = 500):
            r = page.evaluate("(n) => MindCanvas.setLayout(n)", name)
            if wait:
                page.wait_for_timeout(wait)
            return r

        def node_center(nid: str):
            b = page.locator(f'.node[data-id="{nid}"] .box').first.bounding_box()
            if not b:
                raise RuntimeError(f"node not visible: {nid}")
            return b["x"] + b["width"] / 2, b["y"] + b["height"] / 2

        def box(client_rects):
            return all(r[0] >= -1.5 and r[1] >= -1.5 and r[2] <= 1401.5 and r[3] <= 901.5 for r in client_rects)

        def overlaps(nodes: list[dict], tol: float = 1.5) -> list[tuple[str, str]]:
            bad: list[tuple[str, str]] = []
            for i in range(len(nodes)):
                a = nodes[i]
                for j in range(i + 1, len(nodes)):
                    b = nodes[j]
                    if a["x"] + a["w"] - tol > b["x"] and b["x"] + b["w"] - tol > a["x"] and a["y"] + a["h"] - tol > b["y"] and b["y"] + b["h"] - tol > a["y"]:
                        bad.append((a["id"], b["id"]))
            return bad

        def finite_geom(g) -> bool:
            for n in g["nodes"]:
                if not all(map(lambda v: isinstance(v, (int, float)) and v == v and abs(v) != float("inf"), [n["x"], n["y"], n["w"], n["h"]])):
                    return False
            for e in g["edges"]:
                if re.search(r"NaN|undefined|Infinity", e["d"]):
                    return False
            return True

        def edge_nums(d: str) -> list[float]:
            return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", d)]

        def by_id(g) -> dict[str, dict]:
            return {n["id"]: n for n in g["nodes"]}

        def children_of(nid: str) -> list[str]:
            d = data()
            stack = [d["root"]]
            while stack:
                n = stack.pop()
                if n["id"] == nid:
                    return [c["id"] for c in n.get("children") or []]
                stack.extend(n.get("children") or [])
            return []

        # ---------------------------------------------------------------------
        section("0. default document & layout picker UI")
        st0 = state()
        check("default document loads in mindmap (legacy object layout fallback)", st0["layout"] == "mindmap", st0["layout"])
        check("toolbar shows current layout short name", page.locator("#layoutName").text_content() == SHORT["mindmap"], page.locator("#layoutName").text_content())
        btn = page.locator('[data-act="layout"]')
        check("layout toolbar button visible on desktop with menu semantics", btn.is_visible() and btn.get_attribute("aria-haspopup") == "menu" and btn.get_attribute("aria-expanded") == "false")
        btn.click()
        page.wait_for_timeout(160)
        pop = page.locator("#layoutPop")
        pbox = pop.bounding_box()
        check("picker opens from toolbar", pop.is_visible(), pop.get_attribute("hidden"))
        check("picker contains 6 named layout items with previews",
              page.locator("#layoutPop .lay-item").count() == 6 and
              page.evaluate("""() => [...document.querySelectorAll('#layoutPop .lay-item')].map(b => [b.dataset.layout, b.querySelector('b').textContent, b.querySelector('small').textContent.length > 4, !!b.querySelector('svg'), b.querySelectorAll('svg rect, svg path, svg circle').length >= 3])""") ==
              [[k, LABEL[k], True, True, True] for k in LAYOUT_ORDER])
        check("picker active item matches current layout and aria state",
              page.evaluate("() => [...document.querySelectorAll('#layoutPop .lay-item.on')].map(b => [b.dataset.layout, b.getAttribute('aria-checked')])") == [["mindmap", "true"]] and
              btn.get_attribute("aria-expanded") == "true" and "双向思维导图" in (btn.get_attribute("data-tip") or ""))
        check("picker fits inside desktop viewport", pbox and pbox["x"] >= 0 and pbox["y"] >= 0 and pbox["x"] + pbox["width"] <= 1400 and pbox["y"] + pbox["height"] <= 900, pbox)
        page.screenshot(path=str(ART / "layouts-picker.png"))
        page.mouse.click(20, 100)
        page.wait_for_timeout(150)
        check("clicking outside closes picker", not pop.is_visible() and btn.get_attribute("aria-expanded") == "false")
        btn.click()
        page.wait_for_timeout(140)
        page.keyboard.press("Escape")
        page.wait_for_timeout(120)
        check("Esc closes picker first", not pop.is_visible() and btn.get_attribute("aria-expanded") == "false")
        btn.click()
        page.wait_for_timeout(120)
        btn.click()
        page.wait_for_timeout(120)
        check("toolbar layout button toggles picker closed", not pop.is_visible())
        btn.click()
        page.wait_for_timeout(140)
        page.locator('#layoutPop .lay-item[data-layout="org"]').click()
        page.wait_for_timeout(520)
        st = state()
        g = geo()
        check("clicking picker item switches layout and closes picker",
              st["layout"] == "org" and not pop.is_visible() and data()["layout"] == "org" and g["svgLayout"] == "org" and st["dirty"] is True,
              (st["layout"], pop.is_visible(), st["dirty"]))
        check("toolbar name/aria/toast update after switching",
              page.locator("#layoutName").text_content() == SHORT["org"] and "组织结构图" in (btn.get_attribute("data-tip") or "") and
              btn.get_attribute("aria-expanded") == "false" and "组织结构图" in page.locator("#toast").text_content())
        check("org switch auto-fits default document", box([n["cr"] for n in g["nodes"]]) and len(g["nodes"]) == 10, len(g["nodes"]))
        btn.click()
        page.wait_for_timeout(150)
        check("reopened picker marks new layout active", page.evaluate("() => [...document.querySelectorAll('#layoutPop .lay-item.on')].map(b => b.dataset.layout)") == ["org"])
        page.keyboard.press("Escape")
        page.wait_for_timeout(100)

        # ---------------------------------------------------------------------
        section("1. switch all 6 layouts: auto-fit, structure-agnostic invariants, data integrity")
        load(fixture_with_layout("right"), 220)
        before = data()
        check("fixture loads with 19 nodes, 3 relations and clean state",
              len(preorder_ids(DEEP_FIXTURE)) == 19 and state()["layout"] == "right" and state()["dirty"] is False and geo()["rels"] == 3)
        g_right = geo()
        nm = by_id(g_right)
        root = nm["root"]
        check("right layout: root on left, children and grandchildren expand rightward",
              all(nm[k]["x"] >= root["x"] + root["w"] - 0.5 for k in ["a", "b", "c", "d", "e"]) and nm["a1"]["x"] > nm["a"]["x"] + nm["a"]["w"] - 0.5 and nm["a1x"]["x"] > nm["a1"]["x"] + nm["a1"]["w"] - 0.5)
        check("right layout edges use cubic curves", len([e for e in g_right["edges"] if e["d"]]) == 18 and all("C" in e["d"] and not e["cls"].endswith(("fish-spine", "timeline-axis")) for e in g_right["edges"]))
        # right edge endpoints
        e_a1 = [e for e in g_right["edges"] if e["d"]][preorder_ids(DEEP_FIXTURE, True).index("a1")]
        nums = edge_nums(e_a1["d"])
        check("right edge runs from parent right-center to child left-center",
              abs(nums[0] - (nm["a"]["x"] + nm["a"]["w"])) < 0.3 and abs(nums[1] - (nm["a"]["y"] + nm["a"]["h"] / 2)) < 0.3 and abs(nums[-2] - nm["a1"]["x"]) < 0.3 and abs(nums[-1] - (nm["a1"]["y"] + nm["a1"]["h"] / 2)) < 0.3, nums)

        switch_results = []
        for lay in ["mindmap", "org", "logic", "fishbone", "timeline", "right"]:
            ret = set_layout(lay)
            st = state()
            g = geo()
            dnow = data()
            switch_results.append((lay, ret, st, g, dnow))
            exp_edges = 18 + (1 if lay in ("fishbone", "timeline") else 0)
            check(f"{lay}: setLayout -> state/data/svg layout agree", ret is True and st["layout"] == lay and g["layout"] == lay and g["svgLayout"] == lay and dnow["layout"] == lay, (ret, st["layout"], g["svgLayout"], dnow["layout"]))
            check(f"{lay}: all 19 nodes rendered, 18 edges + decor, 3 relations, 7 toggles",
                  len(g["nodes"]) == 19 and len(g["edges"]) == exp_edges and g["rels"] == 3 and g["toggles"] == 7,
                  (len(g["nodes"]), len(g["edges"]), g["rels"], g["toggles"]))
            check(f"{lay}: auto-fit keeps every node box inside viewport", box([n["cr"] for n in g["nodes"]]), st["view"])
            check(f"{lay}: no node overlaps", not overlaps(g["nodes"]), overlaps(g["nodes"])[:2])
            check(f"{lay}: geometry has no NaN/undefined/Infinity", finite_geom(g))
            check(f"{lay}: layout switch left node tree & relations untouched",
                  dnow["root"] == before["root"] and dnow["relations"] == before["relations"] and dnow["meta"] == before["meta"])
            check(f"{lay}: toolbar short label updates", page.locator("#layoutName").text_content() == SHORT[lay], page.locator("#layoutName").text_content())
            check(f"{lay}: notes/tags/icons/links/comments render", g["notes"] == 2 and g["tags"] == 2 and g["icons"] == 2 and g["linkBadges"] == 1, (g["notes"], g["tags"], g["icons"], g["linkBadges"]))
            page.screenshot(path=str(ART / f"layouts-{lay}.png"))
        check("switching back to saved layout restores clean state", state()["dirty"] is False and data() == before)
        check("no page errors while switching layouts", not errors, errors)

        # ---------------------------------------------------------------------
        section("2. per-layout structural semantics")
        geo_by = {lay: (g, by_id(g)) for lay, _r, _s, g, _d in switch_results}

        # mindmap
        gm, nm = geo_by["mindmap"]
        rootm = nm["root"]
        left = sorted(k for k in ["a", "b", "c", "d", "e"] if nm[k]["x"] + nm[k]["w"] <= rootm["x"] + 0.5)
        right = sorted(k for k in ["a", "b", "c", "d", "e"] if nm[k]["x"] >= rootm["x"] + rootm["w"] - 0.5)
        check("mindmap: root centered, branches split on both sides (3 right / 2 left)",
              abs(rootm["x"] + rootm["w"] / 2) < 1 and right == ["a", "b", "c"] and left == ["d", "e"], (left, right))
        check("mindmap edges remain cubic curves", all("C" in e["d"] for e in gm["edges"] if e["d"]))

        # org
        go, no_ = geo_by["org"]
        dm = depth_map(DEEP_FIXTURE)
        rows: dict[int, list[float]] = {}
        for nid, n in no_.items():
            rows.setdefault(dm[nid], []).append(n["y"])
        check("org: every depth forms one aligned row and rows increase downward",
              all(max(ys) - min(ys) < 0.3 for ys in rows.values()) and len(rows) == 5 and
              all(max(rows[d]) < min(rows[d + 1]) for d in range(4)), {d: (min(v), max(v)) for d, v in rows.items()})
        check("org: root centered above all branches", abs(no_["root"]["x"] + no_["root"]["w"] / 2) < 1)
        check("org: siblings ordered left-to-right in data order",
              all(no_[x]["x"] < no_[y]["x"] for x, y in zip(["a", "b", "c", "d", "e"], ["b", "c", "d", "e"])) and
              no_["a1"]["x"] < no_["a2"]["x"] < no_["a3"]["x"] and no_["a1x"]["x"] < no_["a1y"]["x"])
        org_edges_ok = True
        org_edge_detail = ""
        nonroot = preorder_ids(DEEP_FIXTURE, True)
        for idx, nid in enumerate(nonroot):
            e = go["edges"][idx]
            m = re.match(r"^M([-\d.]+),([-\d.]+)V([-\d.]+)H([-\d.]+)V([-\d.]+)$", e["d"])
            p = no_[parent_map(DEEP_FIXTURE)[nid]]
            c = no_[nid]
            if not m:
                org_edges_ok, org_edge_detail = False, e["d"]
                break
            x1, y1, my, x2, y2 = map(float, m.groups())
            if not (abs(x1 - (p["x"] + p["w"] / 2)) < 0.4 and abs(y1 - (p["y"] + p["h"])) < 0.4 and abs(x2 - (c["x"] + c["w"] / 2)) < 0.4 and abs(y2 - c["y"]) < 0.4 and y1 < my < y2):
                org_edges_ok, org_edge_detail = False, (nid, e["d"])
                break
        check("org: all 18 connectors are orthogonal elbows from parent bottom to child top", org_edges_ok, org_edge_detail)
        check("org: deep node sits on 5th tier row", dm["a1x1"] == 4 and no_["a1x1"]["y"] > no_["a1x"]["y"] + no_["a1x"]["h"])

        # logic
        gl, nl = geo_by["logic"]
        cols: dict[int, list[float]] = {}
        for nid, n in nl.items():
            cols.setdefault(dm[nid], []).append(n["x"])
        col_x = {d: sum(v) / len(v) for d, v in cols.items()}
        check("logic: each depth aligns to one column and columns increase left-to-right",
              all(max(v) - min(v) < 0.3 for v in cols.values()) and len(cols) == 5 and
              all(col_x[d] < col_x[d + 1] - 20 for d in range(4)), col_x)
        check("logic: root vertically centered on its subtree", abs(nl["root"]["y"] + nl["root"]["h"] / 2) < 1)
        logic_edges_ok = True
        logic_detail = ""
        bus: dict[str, set[float]] = {}
        for idx, nid in enumerate(nonroot):
            e = gl["edges"][idx]
            m = re.match(r"^M([-\d.]+),([-\d.]+)H([-\d.]+)V([-\d.]+)H([-\d.]+)$", e["d"])
            p = nl[parent_map(DEEP_FIXTURE)[nid]]
            c = nl[nid]
            if not m:
                logic_edges_ok, logic_detail = False, e["d"]
                break
            x1, y1, mx, y2, x2 = map(float, m.groups())
            bus.setdefault(p["id"], set()).add(round(mx, 1))
            if not (abs(x1 - (p["x"] + p["w"])) < 0.4 and abs(y1 - (p["y"] + p["h"] / 2)) < 0.4 and abs(x2 - c["x"]) < 0.4 and abs(y2 - (c["y"] + c["h"] / 2)) < 0.4 and p["x"] + p["w"] - 0.5 <= mx <= c["x"] + 0.5):
                logic_edges_ok, logic_detail = False, (nid, e["d"])
                break
        check("logic: all 18 connectors are horizontal-first bus elbows aligned per parent", logic_edges_ok and all(len(v) == 1 for v in bus.values()), logic_detail or bus)
        spans = {k: (min(nl[s]["y"] for s in subtree_ids(DEEP_FIXTURE, k)), max(nl[s]["y"] + nl[s]["h"] for s in subtree_ids(DEEP_FIXTURE, k))) for k in ["a", "b", "c", "d", "e"]}
        check("logic: sibling subtrees stack compactly without vertical interleaving",
              spans["a"][1] < spans["b"][0] and spans["b"][1] < spans["c"][0] and spans["c"][1] < spans["d"][0] and spans["d"][1] < spans["e"][0], spans)

        # fishbone
        gf, nf = geo_by["fishbone"]
        spine = [e for e in gf["edges"] if "fish-spine" in e["cls"]]
        check("fishbone: one spine decoration path exists", len(spine) == 1 and spine[0]["d"].startswith("M"), spine)
        ms = re.match(r"^M([-\d.]+),([-\d.]+)L([-\d.]+),([-\d.]+)$", spine[0]["d"]) if spine else None
        rootf = nf["root"]
        sp_ok = False
        spine_left = -1e9
        if ms:
            lx, ly, rx2, ry2 = map(float, ms.groups())
            spine_left = lx
            sp_ok = abs(ly - (rootf["y"] + rootf["h"] / 2)) < 0.3 and abs(ry2 - ly) < 0.3 and abs(rx2 - rootf["x"]) < 0.3 and lx <= min(n["x"] for k, n in nf.items() if k != "root") - 10
        check("fishbone: spine runs along fish center from leftmost cluster to fish head (root) at right", sp_ok, spine[0]["d"] if spine else "")
        check("fishbone: root is the rightmost fish head; all bones/causes sit to its left",
              all(n["x"] + n["w"] < rootf["x"] + 1 for k, n in nf.items() if k != "root") and abs(rootf["y"] + rootf["h"] / 2) < 0.3)
        cy0 = rootf["y"] + rootf["h"] / 2
        top_ids = sorted([k for k in ["a", "b", "c", "d", "e"] if nf[k]["y"] + nf[k]["h"] / 2 < cy0], key=lambda k: ["a", "b", "c", "d", "e"].index(k))
        bot_ids = sorted([k for k in ["a", "b", "c", "d", "e"] if nf[k]["y"] + nf[k]["h"] / 2 > cy0], key=lambda k: ["a", "b", "c", "d", "e"].index(k))
        check("fishbone: explicit side=top preserved for a, remaining bones alternate balanced above/below",
              top_ids == ["a", "c", "e"] and bot_ids == ["b", "d"], (top_ids, bot_ids))
        check("fishbone: bones sit clear of spine (top above, bottom below)",
              all(nf[k]["y"] + nf[k]["h"] <= -40 for k in top_ids) and all(nf[k]["y"] >= 40 for k in bot_ids))
        check("fishbone: data order maps right-to-left near fish head on both sides",
              all(nf[x]["x"] + nf[x]["w"] / 2 > nf[y]["x"] + nf[y]["w"] / 2 for x, y in zip(top_ids, top_ids[1:])) and
              all(nf[x]["x"] + nf[x]["w"] / 2 > nf[y]["x"] + nf[y]["w"] / 2 for x, y in zip(bot_ids, bot_ids[1:])))
        outward_ok, outward_detail = True, ""
        side_of_node: dict[str, str] = {}
        for nid, n in nf.items():
            if nid != "root":
                side_of_node[nid] = "top" if n["y"] + n["h"] / 2 < cy0 else "bottom"
        for nid in nonroot:
            p = parent_map(DEEP_FIXTURE)[nid]
            if p == "root":
                continue
            side = side_of_node[p]
            if side == "top":
                if not (nf[nid]["y"] + nf[nid]["h"] < nf[p]["y"] - 10):
                    outward_ok, outward_detail = False, (nid, nf[nid]["y"], nf[p]["y"])
            else:
                if not (nf[nid]["y"] > nf[p]["y"] + nf[p]["h"] + 10):
                    outward_ok, outward_detail = False, (nid, nf[nid]["y"], nf[p]["y"] + nf[p]["h"])
        check("fishbone: causes and sub-causes fan outward away from the spine at every depth", outward_ok, outward_detail)
        f_main_ok, f_deep_ok = True, True
        f_edges = [e for e in gf["edges"] if "fish-spine" not in e["cls"]]
        for idx, nid in enumerate(nonroot):
            e = f_edges[idx]
            if dm[nid] == 1:
                m = re.match(r"^M([-\d.]+),([-\d.]+)L([-\d.]+),([-\d.]+)$", e["d"])
                if not m:
                    f_main_ok = False
                    continue
                x1, y1, x2, y2 = map(float, m.groups())
                c = nf[nid]
                ey = c["y"] + c["h"] if side_of_node[nid] == "top" else c["y"]
                if not (abs(y1 - cy0) < 0.3 and abs(y2 - ey) < 0.4 and abs(x2 - (c["x"] + c["w"] / 2)) < 0.4 and spine_left - 0.5 <= x1 <= rootf["x"] + 0.3):
                    f_main_ok = False
            else:
                if not re.match(r"^M[-\d.]+,[-\d.]+V[-\d.]+H[-\d.]+V[-\d.]+$", e["d"]):
                    f_deep_ok = False
        check("fishbone: main bones are straight diagonal lines from the spine; sub-causes use elbows", f_main_ok and f_deep_ok)

        # timeline
        gt, nt = geo_by["timeline"]
        axis = [e for e in gt["edges"] if "timeline-axis" in e["cls"]]
        check("timeline: one horizontal axis decoration path exists", len(axis) == 1 and axis[0]["d"].startswith("M"))
        ma = re.match(r"^M([-\d.]+),([-\d.]+)L([-\d.]+),([-\d.]+)$", axis[0]["d"]) if axis else None
        roott = nt["root"]
        ax_ok = False
        if ma:
            ax1, ay1, ax2, ay2 = map(float, ma.groups())
            ax_ok = abs(ay1 - (roott["y"] + roott["h"] / 2)) < 0.3 and abs(ay2 - ay1) < 0.3 and abs(ax1 - (roott["x"] + roott["w"])) < 0.3 and ax2 > nt["d"]["x"] + nt["d"]["w"] + 20
        check("timeline: axis runs horizontally from root title right edge past the last event", ax_ok, axis[0]["d"] if axis else "")
        check("timeline: root title is leftmost and vertically centered on axis", abs(roott["y"] + roott["h"] / 2) < 0.3 and all(nt[k]["x"] > roott["x"] + roott["w"] for k in ["a", "b", "c", "d", "e"]))
        ev_ids = ["a", "b", "c", "d", "e"]
        check("timeline: events ordered left-to-right in document order and all sit above the axis",
              all(nt[x]["x"] + nt[x]["w"] / 2 < nt[y]["x"] + nt[y]["w"] / 2 for x, y in zip(ev_ids, ev_ids[1:])) and
              all(nt[k]["y"] + nt[k]["h"] <= -20 for k in ev_ids) and
              abs((nt["a"]["y"] + nt["a"]["h"]) - (nt["e"]["y"] + nt["e"]["h"])) < 0.3)
        check("timeline: five time pills with custom labels and zero-padded ordinals",
              len(gt["pills"]) == 5 and gt["pillTexts"] == ["2024 Q1", "2024 Q2", "03", "04", "2025"], gt["pillTexts"])
        pill_geoms = {p["id"]: p for p in gt["pills"]}
        check("timeline: pills are centered on each event column and on the axis line",
              all(pill_geoms[k] and abs((pill_geoms[k]["nx"] + pill_geoms[k]["x"] + pill_geoms[k]["w"] / 2) - (nt[k]["x"] + nt[k]["w"] / 2)) < 0.4 and
                  abs((pill_geoms[k]["ny"] + pill_geoms[k]["y"] + pill_geoms[k]["h"] / 2) - (roott["y"] + roott["h"] / 2)) < 0.4 for k in ev_ids), pill_geoms)
        stems_by = {s["id"]: s for s in gt["stems"]}
        check("timeline: each event card connects to its pill with a vertical stem",
              len(gt["stems"]) == 5 and all(abs(stems_by[k]["x1"] - stems_by[k]["x2"]) < 0.3 and abs(stems_by[k]["x1"] - nt[k]["w"] / 2) < 0.3 and abs(stems_by[k]["y1"] - nt[k]["h"]) < 0.3 for k in ev_ids))
        det_ids = [k for k in nonroot if dm[k] >= 2]
        check("timeline: all detail nodes sit below the axis", all(nt[k]["y"] > 10 for k in det_ids), [(k, nt[k]["y"]) for k in det_ids[:3]])
        check("timeline: direct details indent from event center and nested details indent 20px per level",
              all(abs((nt[k]["x"] - nt[parent_map(DEEP_FIXTURE)[k]]["x"]) - 20) < 0.4 for k in det_ids if dm[k] >= 3) and
              all(abs((nt[k]["x"] - (nt[parent_map(DEEP_FIXTURE)[k]]["x"] + nt[parent_map(DEEP_FIXTURE)[k]]["w"] / 2)) - 16) < 0.4 for k in det_ids if dm[k] == 2),
              [(k, nt[k]["x"]) for k in det_ids])
        a_det = ["a1", "a1x", "a1x1", "a1y", "a2", "a3"]
        check("timeline: details stack pre-order and sibling events keep their detail columns separate",
              all(nt[x]["y"] < nt[y]["y"] for x, y in zip(a_det, a_det[1:])) and
              max(nt[k]["x"] + nt[k]["w"] for k in a_det) < min(nt[k]["x"] for k in ["b1", "b1x", "b1y", "b2"]))
        tl_edge_ok = True
        tl_edges = [e for e in gt["edges"] if "timeline-axis" not in e["cls"]]
        for idx, nid in enumerate(nonroot):
            d = tl_edges[idx]["d"]
            if dm[nid] == 1:
                if d != "":
                    tl_edge_ok = False
            elif not d.startswith("M"):
                tl_edge_ok = False
        check("timeline: events have no curve edges (pills connect them); details have elbow connectors", tl_edge_ok)

        # ---------------------------------------------------------------------
        section("3. collapse / expand / deep nodes per new layout")
        for lay in NEW_LAYOUTS:
            load(fixture_with_layout(lay), 200)
            g0 = geo()
            base_nodes = len(g0["nodes"])
            check(f"{lay}: starts clean & fully expanded (baseline for view-only collapse)", state()["dirty"] is False and base_nodes == 19, (state()["dirty"], base_nodes))
            page.locator('.node[data-id="a"] .toggle').click()
            page.wait_for_timeout(440)
            g1 = geo()
            d1 = data()
            node_a = next(n for n in d1["root"]["children"] if n["id"] == "a")
            check(f"{lay}: collapsing branch a hides 6 descendants, keeps pill/spine, stays clean",
                  len(g1["nodes"]) == 13 and node_a.get("collapsed") is True and state()["dirty"] is False and
                  (lay != "timeline" or g1["pillTexts"] == ["2024 Q1", "2024 Q2", "03", "04", "2025"]) and
                  (lay != "fishbone" or any("fish-spine" in e["cls"] for e in g1["edges"])) and
                  page.locator('.node[data-id="a"] .toggle.collapsed').count() == 1 and
                  page.locator('.node[data-id="a"] .toggle').text_content() == "6",
                  (len(g1["nodes"]), node_a.get("collapsed"), state()["dirty"], g1["pillTexts"]))
            check(f"{lay}: collapsed layout still fits & has no overlaps/NaN", box([n["cr"] for n in g1["nodes"]]) and not overlaps(g1["nodes"]) and finite_geom(g1))
            # undo/redo of view-only collapse
            page.keyboard.press("Control+z")
            page.wait_for_timeout(420)
            check(f"{lay}: undo restores collapsed branch, still clean", len(geo()["nodes"]) == 19 and state()["dirty"] is False and not any("collapsed" in c for c in data()["root"]["children"]))
            page.keyboard.press("Control+y")
            page.wait_for_timeout(420)
            check(f"{lay}: redo re-collapses branch", len(geo()["nodes"]) == 13)
            # deep node collapse (a1 has 3 descendants: a1x, a1x1, a1y)
            load(fixture_with_layout(lay), 200)
            page.locator('.node[data-id="a1"] .toggle').click()
            page.wait_for_timeout(440)
            gd = geo()
            ids = {n["id"] for n in gd["nodes"]}
            check(f"{lay}: collapsing depth-2 node a1 hides only its subtree (16 visible)",
                  len(gd["nodes"]) == 16 and not ({"a1x", "a1x1", "a1y"} & ids) and {"a2", "a3", "b1", "c1"} <= ids)
            # deep chain node a1x has 1 child (a1x1)
            load(fixture_with_layout(lay), 200)
            page.locator('.node[data-id="a1x"] .toggle').click()
            page.wait_for_timeout(440)
            gx = geo()
            idx = {n["id"] for n in gx["nodes"]}
            check(f"{lay}: collapsing depth-3 node a1x hides a1x1 only (18 visible)", len(gx["nodes"]) == 18 and "a1x1" not in idx and "a1y" in idx)
            # setAll collapse/expand
            load(fixture_with_layout(lay), 200)
            page.locator('[data-act="collapse"]').click()
            page.wait_for_timeout(500)
            gc = geo()
            check(f"{lay}: collapse-all leaves root + 5 bones (6 visible), view-only", len(gc["nodes"]) == 6 and state()["dirty"] is False, len(gc["nodes"]))
            page.locator('[data-act="expand"]').click()
            page.wait_for_timeout(500)
            ge = geo()
            check(f"{lay}: expand-all restores 19 visible nodes & fits", len(ge["nodes"]) == 19 and box([n["cr"] for n in ge["nodes"]]) and state()["dirty"] is False)

        # ---------------------------------------------------------------------
        section("4. focus mode inside new layouts")
        load(fixture_with_layout("org"), 200)
        page.evaluate("() => MindCanvas.focus('a')")
        page.wait_for_timeout(520)
        gfo = geo()
        check("focus inside org temporarily renders subtree in rightward layout without org decor",
              state()["focusId"] == "a" and gfo["svgLayout"] == "right" and len(gfo["nodes"]) == 7 and not any("fish-spine" in e["cls"] or "timeline-axis" in e["cls"] for e in gfo["edges"]) and all("C" in e["d"] for e in gfo["edges"] if e["d"]),
              (state()["focusId"], gfo["svgLayout"], len(gfo["nodes"])))
        page.keyboard.press("ArrowLeft")
        page.wait_for_timeout(520)
        gex = geo()
        check("ArrowLeft on focus root exits focus and restores org layout with all nodes",
              state()["focusId"] is None and gex["svgLayout"] == "org" and len(gex["nodes"]) == 19 and state()["layout"] == "org")
        for lay in ["fishbone", "timeline"]:
            load(fixture_with_layout(lay), 200)
            page.evaluate("() => MindCanvas.focus('b')")
            page.wait_for_timeout(500)
            gf = geo()
            ok_focus = state()["focusId"] == "b" and gf["svgLayout"] == "right" and len(gf["nodes"]) == 5 and not any("fish-spine" in e["cls"] or "timeline-axis" in e["cls"] for e in gf["edges"])
            page.evaluate("() => MindCanvas.exitFocus()")
            page.wait_for_timeout(520)
            gr = geo()
            check(f"{lay}: focus renders subtree in rightward mode; exitFocus restores {lay} with decor",
                  ok_focus and gr["svgLayout"] == lay and len(gr["nodes"]) == 19 and any(("fish-spine" if lay == "fishbone" else "timeline-axis") in e["cls"] for e in gr["edges"]),
                  (state()["focusId"], gf["svgLayout"], len(gf["nodes"]), gr["svgLayout"], len(gr["nodes"])))

        # ---------------------------------------------------------------------
        section("5. undo / redo layout switching & auto-fit")
        load(fixture_with_layout("right"), 200)
        orig = data()
        check("fresh fixture is clean; undo disabled", state()["dirty"] is False and page.locator('[data-act="undo"]').is_disabled())
        set_layout("timeline", 500)
        check("switch right->timeline marks dirty and enables undo", state()["layout"] == "timeline" and state()["dirty"] is True and not page.locator('[data-act="undo"]').is_disabled())
        set_layout("org", 500)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(560)
        g_undo = geo()
        check("undo returns to previous layout (timeline), dirty, refit to viewport",
              state()["layout"] == "timeline" and state()["dirty"] is True and g_undo["svgLayout"] == "timeline" and box([n["cr"] for n in g_undo["nodes"]]) and any("timeline-axis" in e["cls"] for e in g_undo["edges"]))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(560)
        g_undo2 = geo()
        check("second undo returns to saved layout (right) and clean state",
              state()["layout"] == "right" and state()["dirty"] is False and data() == orig and g_undo2["svgLayout"] == "right" and box([n["cr"] for n in g_undo2["nodes"]]) and page.locator('[data-act="undo"]').is_disabled())
        page.keyboard.press("Control+y")
        page.wait_for_timeout(560)
        check("redo reapplies timeline layout, dirty, refit",
              state()["layout"] == "timeline" and state()["dirty"] is True and box([n["cr"] for n in geo()["nodes"]]) and any("timeline-axis" in e["cls"] for e in geo()["edges"]))
        page.keyboard.press("Control+y")
        page.wait_for_timeout(560)
        check("second redo reapplies org layout; node data never touched",
              state()["layout"] == "org" and state()["dirty"] is True and box([n["cr"] for n in geo()["nodes"]]) and data()["root"] == orig["root"] and data()["relations"] == orig["relations"])

        # ---------------------------------------------------------------------
        section("6. selection, reader, extras & inline edit across layouts")
        for lay in LAYOUT_ORDER:
            load(fixture_with_layout(lay), 200)
            c = node_center("b")
            page.mouse.click(c[0], c[1])
            page.wait_for_timeout(360)
            st = state()
            g = geo()
            check(f"{lay}: clicking a node selects it, rings it and opens reader",
                  st["sel"] == "b" and st["readerOpen"] is True and page.locator('.node[data-id="b"].sel').count() == 1 and "B 技术攻关" in page.locator("#rdTitle").text_content(),
                  (st["sel"], st["readerOpen"], page.locator("#rdTitle").text_content()))
            check(f"{lay}: notes, tags, icons, link badge and relations all render",
                  g["notes"] == 2 and g["tags"] == 2 and g["icons"] == 2 and g["linkBadges"] == 1 and g["rels"] == 3,
                  (g["notes"], g["tags"], g["icons"], g["linkBadges"], g["rels"]))
            page.keyboard.press("Escape")
            page.wait_for_timeout(160)
            check(f"{lay}: Esc clears selection & closes reader", state()["sel"] is None and state()["readerOpen"] is False and page.locator(".node.sel").count() == 0)

        for lay in NEW_LAYOUTS:
            load(fixture_with_layout(lay), 200)
            page.evaluate("() => MindCanvas.select('b')")
            page.wait_for_timeout(420)
            page.keyboard.press("F2")
            page.wait_for_timeout(200)
            check(f"{lay}: F2 opens inline editor with current text", page.locator("#editor").is_visible() and page.locator("#editor").input_value() == "B 技术攻关")
            page.locator("#editor").fill("B 技术改造")
            page.wait_for_timeout(120)
            page.keyboard.press("Enter")
            page.wait_for_timeout(460)
            db = data()
            nb = next(x for x in db["root"]["children"] if x["id"] == "b")
            g = geo()
            label = page.locator('.node[data-id="b"] .label').text_content()
            check(f"{lay}: inline edit commits, relayouts and is undoable",
                  nb["text"] == "B 技术改造" and "技术改造" in label and state()["dirty"] is True and finite_geom(g) and not overlaps(g["nodes"]),
                  (nb["text"], label, state()["dirty"]))
            page.keyboard.press("Control+z")
            page.wait_for_timeout(480)
            db2 = data()
            nb2 = next(x for x in db2["root"]["children"] if x["id"] == "b")
            check(f"{lay}: undo restores edited label and layout", nb2["text"] == "B 技术攻关" and "B 技术攻关" in page.locator('.node[data-id="b"] .label').text_content() and finite_geom(geo()))

        # timeline/ordinal via inspector time field
        load(fixture_with_layout("timeline"), 200)
        page.evaluate("() => MindCanvas.select('c')")
        page.wait_for_timeout(520)
        page.locator('#toolbar [data-act="inspector"]').click()
        page.wait_for_timeout(180)
        check("inspector opens with empty time field for event without time", page.locator("#inspector").is_visible() and page.locator("#fTime").input_value() == "")
        page.locator("#fTime").fill("2024 Q3")
        page.wait_for_timeout(180)
        check("typing time updates timeline pill live", page.locator('.node[data-id="c"] .tl-time').text_content() == "2024 Q3")
        page.keyboard.press("Escape")
        page.wait_for_timeout(480)
        dc = data()
        nc = next(x for x in dc["root"]["children"] if x["id"] == "c")
        check("inspector time label commits to node.time (dirty)",
              not page.locator("#inspector").is_visible() and nc.get("time") == "2024 Q3" and state()["dirty"] is True and page.locator('.node[data-id="c"] .tl-time').text_content() == "2024 Q3")
        page.keyboard.press("Control+z")
        page.wait_for_timeout(500)
        dc2 = data()
        nc2 = next(x for x in dc2["root"]["children"] if x["id"] == "c")
        check("undo removes inspector time label and restores zero-padded ordinal pill",
              "time" not in nc2 and page.locator('.node[data-id="c"] .tl-time').text_content() == "03", (nc2.get("time"), page.locator('.node[data-id="c"] .tl-time').text_content()))
        # existing time shown in inspector & clearing -> ordinal 01
        page.evaluate("() => MindCanvas.select('a')")
        page.wait_for_timeout(500)
        page.locator('#toolbar [data-act="inspector"]').click()
        page.wait_for_timeout(180)
        check("inspector shows existing time label for event a", page.locator("#fTime").input_value() == "2024 Q1")
        page.locator("#fTime").fill("")
        page.wait_for_timeout(150)
        page.keyboard.press("Escape")
        page.wait_for_timeout(480)
        da = data()
        na = next(x for x in da["root"]["children"] if x["id"] == "a")
        check("clearing time removes node.time and shows ordinal 01", "time" not in na and page.locator('.node[data-id="a"] .tl-time').text_content() == "01")
        page.keyboard.press("Control+z")
        page.wait_for_timeout(480)
        check("undo restores 2024 Q1 pill", page.locator('.node[data-id="a"] .tl-time').text_content() == "2024 Q1")

        # time value also editable via inspector in other layouts without changing data
        load(fixture_with_layout("fishbone"), 200)
        page.evaluate("() => MindCanvas.select('b')")
        page.wait_for_timeout(450)
        page.locator('#toolbar [data-act="inspector"]').click()
        page.wait_for_timeout(160)
        page.locator("#fTime").fill("第二阶段")
        page.wait_for_timeout(120)
        page.keyboard.press("Escape")
        page.wait_for_timeout(460)
        nb = next(x for x in data()["root"]["children"] if x["id"] == "b")
        check("fishbone/org/logic layouts ignore time visually but preserve node.time in data", nb.get("time") == "第二阶段" and page.locator(".tl-pill").count() == 0)

        # ---------------------------------------------------------------------
        section("7. drag & drop ordering, reparenting, drop indicators")
        def drag(page_, src: str, dst: str, fx: float, fy: float, release: bool = True, settle: int = 460):
            sb = page_.locator(f'.node[data-id="{src}"] .box').first.bounding_box()
            db = page_.locator(f'.node[data-id="{dst}"] .box').first.bounding_box()
            x0, y0 = sb["x"] + sb["width"] / 2, sb["y"] + sb["height"] / 2
            x1, y1 = db["x"] + db["width"] * fx, db["y"] + db["height"] * fy
            page_.mouse.move(x0, y0)
            page_.mouse.down()
            page_.mouse.move(x0 + 10, y0 + 3, steps=3)
            page_.mouse.move(x1, y1, steps=10)
            page_.wait_for_timeout(140)
            info = page_.evaluate("""() => {
              const d = document.getElementById('dropline');
              return {display: d.style.display, w: +d.getAttribute('width'), h: +d.getAttribute('height'),
                      x: d.getAttribute('x'), y: d.getAttribute('y'),
                      drop: [...document.querySelectorAll('.node.drop')].map(n => n.dataset.id),
                      drag: [...document.querySelectorAll('.node.dragging')].map(n => n.dataset.id)};
            }""")
            if release:
                page_.mouse.up()
                page_.wait_for_timeout(settle)
            return info

        # org horizontal reorder + reparent
        load(fixture_with_layout("org"), 220)
        ga0 = by_id(geo())
        info = drag(page, "e", "a", 0.08, 0.5)
        check("org drag: drop indicator is a vertical bar on the left of target", info["display"] == "" and info["w"] == 3 and abs(info["h"] - ga0["a"]["h"]) < 0.5 and float(info["x"]) < ga0["a"]["x"], info)
        check("org drag: dropping before a reorders root children & rerenders left-to-right", children_of("root") == ["e", "a", "b", "c", "d"] and by_id(geo())["e"]["x"] < by_id(geo())["a"]["x"] and state()["dirty"] is True, children_of("root"))
        ge1 = by_id(geo())
        info = drag(page, "e", "a", 0.92, 0.5)
        check("org drag: right edge indicator sits right of target and inserts after it", info["w"] == 3 and float(info["x"]) > ge1["a"]["x"] + ge1["a"]["w"] and children_of("root") == ["a", "e", "b", "c", "d"], (info, children_of("root")))
        ge2 = by_id(geo())
        check("org drag: visual row order matches new data order", ge2["a"]["x"] < ge2["e"]["x"] < ge2["b"]["x"])
        info = drag(page, "d", "a", 0.5, 0.5)
        ga3 = by_id(geo())
        check("org drag: dropping on centre reparents as child (drop ring shown, no line)",
              info["display"] == "none" and info["drop"] == ["a"] and children_of("a") == ["a1", "a2", "a3", "d"] and children_of("root") == ["a", "e", "b", "c"] and
              ga3["d"]["y"] > ga3["a"]["y"] + ga3["a"]["h"] and abs(ga3["d"]["y"] - ga3["a1"]["y"]) < 0.5 and ga3["d"]["x"] > ga3["a3"]["x"],
              (info, children_of("a"), children_of("root")))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(480)
        check("org drag undo restores d to root sibling order", children_of("root") == ["a", "e", "b", "c", "d"] and children_of("a") == ["a1", "a2", "a3"])

        # fishbone reorder / reparent / side hint preservation
        load(fixture_with_layout("fishbone"), 220)
        gb0 = by_id(geo())
        info = drag(page, "e", "c", 0.9, 0.5)
        gb1 = by_id(geo())
        order1 = children_of("root")
        top1 = [k for k in order1 if gb1[k]["y"] + gb1[k]["h"] / 2 < 0]
        bot1 = [k for k in order1 if gb1[k]["y"] + gb1[k]["h"] / 2 > 0]
        check("fishbone drag: horizontal indicator on right edge inserts before target (reversed visual order)",
              info["display"] == "" and info["w"] == 3 and order1 == ["a", "b", "e", "c", "d"] and gb1["e"]["y"] + gb1["e"]["h"] / 2 < 0,
              (info, order1))
        check("fishbone drag: top/bottom sides stay balanced and each side keeps right-to-left data order",
              abs(len(top1) - len(bot1)) <= 1 and len(top1) >= 2 and len(bot1) >= 1 and
              all(gb1[x]["x"] > gb1[y]["x"] for x, y in zip(top1, top1[1:])) and all(gb1[x]["x"] > gb1[y]["x"] for x, y in zip(bot1, bot1[1:])),
              (top1, bot1))
        d_side = next(x for x in data()["root"]["children"] if x["id"] == "e")
        check("fishbone drag: dropped bone gets explicit side hint, explicit a stays top", d_side.get("side") == "top" and next(x for x in data()["root"]["children"] if x["id"] == "a").get("side") == "top")
        page.keyboard.press("Control+z")
        page.wait_for_timeout(480)
        check("fishbone drag undo restores order and removes assigned side hint",
              children_of("root") == ["a", "b", "c", "d", "e"] and
              next(x for x in data()["root"]["children"] if x["id"] == "a").get("side") == "top" and
              all("side" not in x for x in data()["root"]["children"] if x["id"] != "a"),
              [(x["id"], x.get("side")) for x in data()["root"]["children"]])

        load(fixture_with_layout("fishbone"), 220)
        info = drag(page, "c", "b", 0.5, 0.5)
        gb2 = by_id(geo())
        check("fishbone drag: reparenting cause onto bottom bone places it outward below that bone",
              info["drop"] == ["b"] and children_of("b") == ["b1", "b2", "c"] and children_of("root") == ["a", "b", "d", "e"] and
              gb2["c"]["y"] > gb2["b"]["y"] + gb2["b"]["h"] + 10 and gb2["c1"]["y"] > gb2["c"]["y"] + gb2["c"]["h"],
              (children_of("b"), children_of("root"), gb2["c"]["y"], gb2["b"]["y"] + gb2["b"]["h"]))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(480)

        load(fixture_with_layout("fishbone"), 220)
        info = drag(page, "a", "root", 0.5, 0.5)
        gb3 = by_id(geo())
        last = next(x for x in data()["root"]["children"] if x["id"] == "a")
        check("fishbone drag: dropping existing top bone onto root keeps its top hint (re-appended at end)",
              info["drop"] == ["root"] and children_of("root") == ["b", "c", "d", "e", "a"] and last.get("side") == "top" and gb3["a"]["y"] + gb3["a"]["h"] / 2 < 0,
              (children_of("root"), last.get("side")))

        # logic vertical ordering + reparent
        load(fixture_with_layout("logic"), 220)
        gl0 = by_id(geo())
        info = drag(page, "a3", "a1", 0.5, 0.12)
        gl1 = by_id(geo())
        check("logic drag: horizontal drop bar above target; dropping before a1 reorders children",
              info["display"] == "" and info["h"] == 3 and abs(info["w"] - gl0["a1"]["w"]) < 0.5 and float(info["y"]) < gl0["a1"]["y"] and
              children_of("a") == ["a3", "a1", "a2"] and gl1["a3"]["y"] < gl1["a1"]["y"] < gl1["a2"]["y"] and abs(gl1["a3"]["x"] - gl1["a1"]["x"]) < 0.5,
              (info, children_of("a")))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(480)
        load(fixture_with_layout("logic"), 220)
        info = drag(page, "c2", "b", 0.5, 0.5)
        gl2 = by_id(geo())
        check("logic drag: dropping on a column node reparents and aligns to its new depth column",
              info["drop"] == ["b"] and children_of("b") == ["b1", "b2", "c2"] and children_of("c") == ["c1"] and
              abs(gl2["c2"]["x"] - gl2["b1"]["x"]) < 0.5 and gl2["c2"]["x"] > gl2["b"]["x"] + gl2["b"]["w"],
              (children_of("b"), gl2["c2"]["x"], gl2["b1"]["x"]))

        # timeline event + detail drag
        load(fixture_with_layout("timeline"), 220)
        gt0 = by_id(geo())
        info = drag(page, "e", "a", 0.08, 0.5)
        gt1 = by_id(geo())
        check("timeline drag: vertical drop bar before first event moves e to front and reorders pills",
              info["display"] == "" and info["w"] == 3 and float(info["x"]) < gt0["a"]["x"] and
              children_of("root") == ["e", "a", "b", "c", "d"] and gt1["e"]["x"] < gt1["a"]["x"] < gt1["b"]["x"] and
              geo()["pillTexts"] == ["2025", "2024 Q1", "2024 Q2", "04", "05"],
              (info, children_of("root"), geo()["pillTexts"]))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(500)
        check("timeline event drag undo restores order and original pill texts", children_of("root") == ["a", "b", "c", "d", "e"] and geo()["pillTexts"] == ["2024 Q1", "2024 Q2", "03", "04", "2025"])
        load(fixture_with_layout("timeline"), 220)
        gt2 = by_id(geo())
        info = drag(page, "a2", "a1", 0.5, 0.12)
        gt3 = by_id(geo())
        check("timeline drag: detail reorder uses horizontal drop bar and stacks a2 above a1",
              info["display"] == "" and info["h"] == 3 and abs(info["w"] - gt2["a1"]["w"]) < 0.5 and float(info["y"]) < gt2["a1"]["y"] and
              children_of("a") == ["a2", "a1", "a3"] and gt3["a2"]["y"] < gt3["a1"]["y"] < gt3["a3"]["y"] and abs(gt3["a2"]["x"] - gt3["a1"]["x"]) < 0.5,
              (info, children_of("a")))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(480)
        load(fixture_with_layout("timeline"), 220)
        info = drag(page, "a2", "b", 0.5, 0.5)
        gt4 = by_id(geo())
        check("timeline drag: dropping detail on another event reparents it below that event",
              info["drop"] == ["b"] and children_of("b") == ["b1", "b2", "a2"] and children_of("a") == ["a1", "a3"] and
              gt4["a2"]["y"] > 10 and abs(gt4["a2"]["x"] - (gt4["b"]["x"] + gt4["b"]["w"] / 2 + 16)) < 1.5,
              (children_of("b"), gt4["a2"]["x"], gt4["b"]["x"] + gt4["b"]["w"] / 2 + 16))

        # right legacy vertical drag, mindmap sides preserved
        load(fixture_with_layout("right"), 220)
        gr0 = by_id(geo())
        info = drag(page, "e", "a", 0.5, 0.12)
        gr1 = by_id(geo())
        check("right layout drag keeps vertical ordering with horizontal drop bar",
              info["display"] == "" and info["h"] == 3 and abs(info["w"] - gr0["a"]["w"]) < 0.5 and float(info["y"]) < gr0["a"]["y"] and
              children_of("root") == ["e", "a", "b", "c", "d"] and gr1["e"]["y"] < gr1["a"]["y"],
              (info, children_of("root")))
        page.keyboard.press("Control+z")
        page.wait_for_timeout(480)
        load(fixture_with_layout("mindmap"), 220)
        info = drag(page, "a", "root", 0.12, 0.5)
        gm2 = by_id(geo())
        last_a = next(x for x in data()["root"]["children"] if x["id"] == "a")
        check("mindmap drag onto root left zone assigns side=left and moves branch left of root",
              info["drop"] == ["root"] and last_a.get("side") == "left" and gm2["a"]["x"] + gm2["a"]["w"] <= gm2["root"]["x"] + 1,
              (last_a.get("side"), gm2["a"]["x"], gm2["root"]["x"]))

        # ---------------------------------------------------------------------
        section("8. keyboard spatial navigation")
        load(fixture_with_layout("org"), 220)
        page.evaluate("() => MindCanvas.select('root')")
        page.wait_for_timeout(480)
        page.keyboard.press("ArrowDown")
        page.wait_for_timeout(260)
        sel1 = state()["sel"]
        gorg = by_id(geo())
        check("org ArrowDown from root selects a first-level branch below", sel1 in ["a", "b", "c", "d", "e"] and gorg[sel1]["y"] > gorg["root"]["y"], sel1)
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(260)
        sel2 = state()["sel"]
        check("org ArrowRight moves to a node to the right on the same tier", sel2 in ["a", "b", "c", "d", "e"] and by_id(geo())[sel2]["x"] > gorg[sel1]["x"], (sel1, sel2))
        page.keyboard.press("ArrowUp")
        page.wait_for_timeout(260)
        sel3 = state()["sel"]
        check("org ArrowUp from a branch returns to root above", sel3 == "root" and by_id(geo())[sel1]["y"] > by_id(geo())["root"]["y"], sel3)

        load(fixture_with_layout("timeline"), 220)
        page.evaluate("() => MindCanvas.select('a')")
        page.wait_for_timeout(460)
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(260)
        check("timeline ArrowRight moves from event a to event b", state()["sel"] == "b", state()["sel"])
        page.keyboard.press("ArrowDown")
        page.wait_for_timeout(260)
        seld = state()["sel"]
        check("timeline ArrowDown moves from event b to one of its details below the axis", seld in ["b1", "b2"] and by_id(geo())[seld]["y"] > 10, seld)

        load(fixture_with_layout("fishbone"), 220)
        page.evaluate("() => MindCanvas.select('root')")
        page.wait_for_timeout(460)
        page.keyboard.press("ArrowLeft")
        page.wait_for_timeout(260)
        self_ = state()["sel"]
        gfb = by_id(geo())
        check("fishbone ArrowLeft from fish head selects a main bone to its left", self_ in ["a", "b", "c", "d", "e"] and gfb[self_]["x"] + gfb[self_]["w"] < gfb["root"]["x"], self_)

        load(fixture_with_layout("logic"), 220)
        page.evaluate("() => MindCanvas.select('root')")
        page.wait_for_timeout(460)
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(260)
        sel_first = state()["sel"]
        check("logic keeps legacy dir-based navigation (root right -> first branch a)", sel_first == "a", sel_first)
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(260)
        check("logic right again enters middle child of a (a2)", state()["sel"] == "a2", state()["sel"])
        page.keyboard.press("ArrowLeft")
        page.wait_for_timeout(260)
        check("logic ArrowLeft returns to parent a", state()["sel"] == "a", state()["sel"])

        load(fixture_with_layout("right"), 220)
        page.evaluate("() => MindCanvas.select('a1')")
        page.wait_for_timeout(460)
        page.keyboard.press("ArrowLeft")
        page.wait_for_timeout(260)
        check("legacy right layout ArrowLeft from depth-2 node selects its parent", state()["sel"] == "a", state()["sel"])
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(260)
        check("legacy right layout ArrowRight from branch enters its middle child", state()["sel"] == "a2", state()["sel"])
        page.keyboard.press("ArrowDown")
        page.wait_for_timeout(260)
        check("legacy right layout ArrowDown moves to next sibling", state()["sel"] == "a3", state()["sel"])

        # ---------------------------------------------------------------------
        section("9. large map (253 nodes) across all 6 layouts")
        LARGE, large_n = make_large_fixture()
        load(LARGE, 260)
        large_before = data()
        check("large fixture has 253 nodes and 6 relations", large_n == 253 and len(preorder_ids(LARGE)) == 253 and state()["layout"] == "right" and len(geo()["nodes"]) == 253)
        for lay in ["mindmap", "org", "logic", "fishbone", "timeline", "right"]:
            ret = set_layout(lay, 620)
            res = page.evaluate("""() => {
              const nodes = [...document.querySelectorAll('#nodes .node')].map(g => {
                const m = /translate\\(([-\\d.]+),([-\\d.]+)\\)/.exec(g.getAttribute('transform') || '');
                const b = g.querySelector('.box'); const r = b.getBoundingClientRect();
                return {id: g.dataset.id, x: m ? +m[1] : NaN, y: m ? +m[2] : NaN, w: +b.getAttribute('width'), h: +b.getAttribute('height'), cr: [r.left, r.top, r.right, r.bottom]};
              });
              const edges = [...document.querySelectorAll('#edges path.edge')].map(p => p.getAttribute('d') || '');
              let overlaps = 0, ex = null;
              for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
                const a = nodes[i], b = nodes[j];
                if (a.x + a.w - 1.5 > b.x && b.x + b.w - 1.5 > a.x && a.y + a.h - 1.5 > b.y && b.y + b.h - 1.5 > a.y) { overlaps++; if (!ex) ex = [a.id, b.id]; }
              }
              const bad = nodes.filter(n => !isFinite(n.x) || !isFinite(n.y) || !isFinite(n.w) || !isFinite(n.h)).length;
              const badEdge = edges.filter(d => /NaN|undefined|Infinity/.test(d)).length;
              const outside = nodes.filter(n => n.cr[0] < -2 || n.cr[1] < -2 || n.cr[2] > innerWidth + 2 || n.cr[3] > innerHeight + 2).length;
              return {n: nodes.length, bad, badEdge, overlaps, ex, outside, k: MindCanvas.getState().view.k, edges: edges.length, rels: document.querySelectorAll('#rels .rel').length, svgLayout: document.getElementById('svg').dataset.layout, layout: MindCanvas.getState().layout};
            }""")
            dnow = data()
            check(f"large {lay}: 253 nodes, no NaN/Infinity, no overlaps, zero outside viewport (auto-fit)",
                  ret is True and res["layout"] == lay and res["svgLayout"] == lay and res["n"] == 253 and res["bad"] == 0 and res["badEdge"] == 0 and res["overlaps"] == 0 and res["outside"] == 0 and res["k"] >= 0.04,
                  res)
            check(f"large {lay}: 252 edges + decor, 6 relations, node tree unchanged", res["edges"] == 252 + (1 if lay in ("fishbone", "timeline") else 0) and res["rels"] == 6 and dnow["root"] == large_before["root"] and dnow["relations"] == large_before["relations"], res)
        check("large map: switching back to saved right layout is clean again", state()["layout"] == "right" and state()["dirty"] is False)
        check("no page errors during large map switches", not errors, errors)

        # ---------------------------------------------------------------------
        section("10. SVG / PNG / HTML exports from new layouts")
        def file_download(label: str, out_name: str, timeout: int = 30000) -> Path:
            out = ART / out_name
            page.locator('[data-act="file"]').click()
            page.wait_for_timeout(140)
            with page.expect_download(timeout=timeout) as dl:
                page.locator("#menu button", has_text=label).first.click()
            dl.value.save_as(str(out))
            return out

        load(fixture_with_layout("fishbone"), 260)
        fish_geo = geo()
        fish_data = data()
        svg_path = file_download("导出 SVG 矢量图", "layouts-fishbone.svg")
        svg_text = svg_path.read_text(encoding="utf-8")
        check("fishbone SVG export contains header, labels and self-contained markup",
              "<svg" in svg_text and 'data-layout="fishbone"' in svg_text and "A 战略规划" in svg_text and "<script" not in svg_text and svg_text.count("<svg") == 1 and len(svg_text) > 50000,
              len(svg_text))
        check("fishbone SVG export keeps spine decor with real coordinates",
              re.search(r'class="edge fish-spine"[^>]*d="M-?[\d.]+,-?[\d.]+L-?[\d.]+,-?[\d.]+"', svg_text) is not None)
        # geometry attribute NaN check (ignore inlined KaTeX CSS/base64 font blobs)
        body_wo_style = re.sub(r"<style[\s\S]*?</style>", "", svg_text)
        check("fishbone SVG export: no NaN/undefined in geometry attributes", re.search(r'(?:d|transform|width|height|x|y|viewBox)="[^"]*(?:NaN|undefined|Infinity)[^"]*"', body_wo_style) is None)
        # reopen SVG offline
        ctx_svg = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
        ps = ctx_svg.new_page()
        svg_err: list[str] = []
        ps.on("pageerror", lambda e: svg_err.append(str(e)))
        ps.goto(svg_path.resolve().as_uri(), wait_until="load")
        page_ok = ps.evaluate("() => !!document.querySelector('svg') && document.querySelectorAll('.node').length === 19 && !!document.querySelector('.fish-spine') && document.querySelector('svg').textContent.includes('A 战略规划')")
        ctx_svg.close()
        check("exported fishbone SVG opens offline as a standalone SVG with all 19 nodes & spine", page_ok and not svg_err, svg_err)

        png_path = file_download("导出 PNG 图片", "layouts-fishbone.png")
        png_bytes = png_path.read_bytes()
        pw = int.from_bytes(png_bytes[16:20], "big") if len(png_bytes) > 24 else 0
        ph = int.from_bytes(png_bytes[20:24], "big") if len(png_bytes) > 24 else 0
        check("fishbone PNG export downloads a valid PNG image", png_bytes[:8] == b"\x89PNG\r\n\x1a\n" and len(png_bytes) > 20000 and pw > 600 and ph > 400, (len(png_bytes), pw, ph))

        html_path = file_download("导出 HTML", "layouts-fishbone.html")
        html_text = html_path.read_text(encoding="utf-8")
        check("fishbone HTML export embeds layout, viewLocked and self-contained app",
              '"layout":"fishbone"' in html_text and '"viewLocked":true' in html_text and 'id="mindcanvas-data"' in html_text and len(html_text) > 800000, len(html_text))
        ctx_html = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
        ph_page = ctx_html.new_page()
        html_errs: list[str] = []
        ph_page.on("pageerror", lambda e: html_errs.append(str(e)))
        ph_page.goto(html_path.resolve().as_uri(), wait_until="load")
        ph_page.wait_for_timeout(950)
        re_data = ph_page.evaluate("() => MindCanvas.getData()")
        re_state = ph_page.evaluate("() => MindCanvas.getState()")
        re_dom = ph_page.evaluate("() => ({n: document.querySelectorAll('#nodes .node').length, spine: !!document.querySelector('.fish-spine'), labels: [...document.querySelectorAll('#nodes .label')].map(e => e.textContent).join('|'), name: document.getElementById('layoutName').textContent, svgLayout: document.getElementById('svg').dataset.layout, pills: document.querySelectorAll('.tl-pill').length})")
        check("reopened fishbone HTML runs offline in fishbone layout with same data and labels",
              re_state["layout"] == "fishbone" and re_state["dirty"] is False and re_data["root"] == fish_data["root"] and re_data["relations"] == fish_data["relations"] and
              re_dom["n"] == 19 and re_dom["spine"] and re_dom["svgLayout"] == "fishbone" and re_dom["name"] == SHORT["fishbone"] and re_dom["pills"] == 0 and "A 战略规划" in re_dom["labels"] and not html_errs,
              (re_state["layout"], re_dom, html_errs))
        ph_page.screenshot(path=str(ART / "layouts-fishbone-reopen.png"))
        ctx_html.close()

        load(fixture_with_layout("timeline"), 260)
        tl_data = data()
        tl_svg = file_download("导出 SVG 矢量图", "layouts-timeline.svg").read_text(encoding="utf-8")
        check("timeline SVG export keeps axis decor and time pills/labels",
              'data-layout="timeline"' in tl_svg and re.search(r'class="edge timeline-axis"[^>]*d="M-?[\d.]+,-?[\d.]+L-?[\d.]+,-?[\d.]+"', tl_svg) is not None and
              tl_svg.count('class="tl-pill"') == 5 and all(x in tl_svg for x in ["2024 Q1", "2024 Q2", ">2025<"]))
        tl_body = re.sub(r"<style[\s\S]*?</style>", "", tl_svg)
        check("timeline SVG export geometry has no NaN/undefined and no script", re.search(r'(?:d|transform|width|height|x|y|viewBox)="[^"]*(?:NaN|undefined|Infinity)[^"]*"', tl_body) is None and "<script" not in tl_svg)
        tl_png = file_download("导出 PNG 图片", "layouts-timeline.png").read_bytes()
        check("timeline PNG export is valid", tl_png[:8] == b"\x89PNG\r\n\x1a\n" and len(tl_png) > 20000 and int.from_bytes(tl_png[16:20], "big") > 600, len(tl_png))
        tl_html_path = file_download("导出 HTML", "layouts-timeline.html")
        ctx_html2 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
        pt = ctx_html2.new_page()
        tl_errs: list[str] = []
        pt.on("pageerror", lambda e: tl_errs.append(str(e)))
        pt.goto(tl_html_path.resolve().as_uri(), wait_until="load")
        pt.wait_for_timeout(950)
        tl_state = pt.evaluate("() => MindCanvas.getState()")
        tl_data2 = pt.evaluate("() => MindCanvas.getData()")
        tl_dom = pt.evaluate("() => ({n: document.querySelectorAll('#nodes .node').length, axis: !!document.querySelector('.timeline-axis'), pills: [...document.querySelectorAll('.tl-time')].map(e => e.textContent), name: document.getElementById('layoutName').textContent, svgLayout: document.getElementById('svg').dataset.layout, labels: [...document.querySelectorAll('#nodes .label')].map(e => e.textContent).join('|')})")
        check("reopened timeline HTML runs offline with axis, time pills & identical data",
              tl_state["layout"] == "timeline" and tl_state["dirty"] is False and tl_data2["root"] == tl_data["root"] and tl_data2["relations"] == tl_data["relations"] and
              tl_dom["n"] == 19 and tl_dom["axis"] and tl_dom["pills"] == ["2024 Q1", "2024 Q2", "03", "04", "2025"] and tl_dom["name"] == SHORT["timeline"] and tl_dom["svgLayout"] == "timeline" and "A 战略规划" in tl_dom["labels"] and not tl_errs,
              (tl_state["layout"], tl_dom, tl_errs))
        pt.screenshot(path=str(ART / "layouts-timeline-reopen.png"))
        ctx_html2.close()

        # API SVG export for org/logic contains no decor classes
        load(fixture_with_layout("org"), 220)
        org_svg = page.evaluate("() => MindCanvas.exportSVG()")
        check("MindCanvas.exportSVG in org has labels and no fish/timeline decor elements (CSS rules are static)", "A 战略规划" in org_svg and 'class="edge fish-spine"' not in org_svg and 'class="edge timeline-axis"' not in org_svg)
        load(fixture_with_layout("logic"), 220)
        logic_svg = page.evaluate("() => MindCanvas.exportSVG()")
        check("MindCanvas.exportSVG in logic has labels and no NaN geometry", "A 战略规划" in logic_svg and re.search(r'(?:d|transform)="[^"]*NaN', re.sub(r"<style[\s\S]*?</style>", "", logic_svg)) is None)
        check("no page errors during exports", not errors, errors)

        # ---------------------------------------------------------------------
        section("11. old JSON / unknown layout fallback / data preservation / smart view")
        canon_text = CANON.read_text(encoding="utf-8")
        canon = json.loads(canon_text)
        page.evaluate("(t) => MindCanvas.load(t)", canon_text)
        page.wait_for_timeout(260)
        cstate = state()
        cdata = data()
        ok_tree, tree_msg = compare_tree(canon["root"], cdata["root"])

        def count_notes_and_nodes(node):
            cnt, chars = 1, len(node.get("note") or "")
            for c in node.get("children") or []:
                a, b = count_notes_and_nodes(c)
                cnt += a; chars += b
            return cnt, chars

        cn, cchars = count_notes_and_nodes(cdata["root"])
        check("canonical default JSON: string layout loads as mindmap with 5 relations", cstate["layout"] == "mindmap" and cdata["layout"] == "mindmap" and len(cdata["relations"]) == 5 and cdata["relations"] == canon["relations"], (cstate["layout"], canon.get("layout"), len(cdata.get("relations") or [])))
        check("canonical default JSON: all 40 nodes & 9542 note chars preserved, no key lost",
              ok_tree and cn == 40 and cchars == 9542 and cstate["nodes"] == 40 and tree_msg == "", (tree_msg, cstate["nodes"], cchars))
        check("canonical default JSON: metadata intact", all(cdata["meta"].get(k) == v for k, v in canon["meta"].items()), cdata["meta"])
        set_layout("timeline", 500)
        set_layout("fishbone", 500)
        cd2 = data()
        check("canonical default JSON: switching layouts leaves all 40 nodes/notes/relations untouched",
              cd2["root"] == cdata["root"] and cd2["relations"] == cdata["relations"] and cd2["layout"] == "fishbone" and state()["nodes"] == 40)
        page.locator('[data-act="expand"]').click()
        page.wait_for_timeout(540)
        check("default dataset renders 40 nodes in fishbone after expand-all", len(geo()["nodes"]) == 40 and box([n["cr"] for n in geo()["nodes"]]) and not overlaps(geo()["nodes"]), len(geo()["nodes"]))

        # Legacy object layout in an otherwise full document must still fall back to mindmap without losing data.
        legacy_doc = copy.deepcopy(canon)
        legacy_doc["layout"] = {"direction": "right"}
        page.evaluate("(d) => MindCanvas.load(d)", legacy_doc)
        page.wait_for_timeout(300)
        lstate, ldata = state(), data()
        l_ok, l_msg = compare_tree(canon["root"], ldata["root"])
        check("legacy object layout falls back to mindmap while preserving tree, notes, metadata and relations",
              lstate["layout"] == "mindmap" and ldata["layout"] == "mindmap" and l_ok and ldata["relations"] == canon["relations"] and lstate["nodes"] == 40 and tree_msg == "",
              (lstate["layout"], ldata["layout"], lstate["nodes"], l_msg))
        page.evaluate("(d) => MindCanvas.load(d)", canon)
        page.wait_for_timeout(300)

        fallback_cases = [
            ({"direction": "right"}, "mindmap"), ({"type": "tree", "direction": "left"}, "mindmap"), (None, "mindmap"),
            ("", "mindmap"), ("unknown-layout", "mindmap"), ("ORG", "mindmap"), (["org"], "mindmap"), (123, "mindmap"), (True, "mindmap"),
            ("right", "right"), ("mindmap", "mindmap"), ("org", "org"), ("logic", "logic"), ("fishbone", "fishbone"), ("timeline", "timeline"),
        ]
        fb_ok, fb_detail = True, ""
        for val, exp in fallback_cases:
            doc = {"root": {"id": "r", "text": "T", "children": [{"id": "a", "text": "A", "time": 2024}]}, "layout": val}
            got = page.evaluate("""(d) => { MindCanvas.load(d); const st = MindCanvas.getState(); const data = MindCanvas.getData();
                return {layout: st.layout, dataLayout: data.layout, time: data.root.children[0].time, nodes: document.querySelectorAll('#nodes .node').length}; }""", doc)
            if got["layout"] != exp or got["dataLayout"] != exp or got["time"] != "2024" or got["nodes"] != 2:
                fb_ok, fb_detail = False, (val, exp, got)
                break
        check("unknown/missing/non-string/legacy layouts safely fall back to mindmap; known layouts accepted; numeric time normalized", fb_ok, fb_detail)

        # setLayout validation
        page.evaluate("(d) => MindCanvas.load(d)", fixture_with_layout("org"))
        page.wait_for_timeout(160)
        for bad in ["bogus", "", None, "ORG", 5]:
            r = page.evaluate("(v) => MindCanvas.setLayout(v)", bad)
            if r is not False or state()["layout"] != "org" or state()["dirty"] is not False:
                check("setLayout rejects invalid layout names without mutating state", False, (bad, r, state()["layout"], state()["dirty"]))
                break
        else:
            check("setLayout rejects invalid layout names without mutating state", True)

        # extra custom node fields preserved across switches
        load(DEEP_FIXTURE, 200)
        before_x = data()
        a1 = next(c for c in next(c for c in before_x["root"]["children"] if c["id"] == "a")["children"] if c["id"] == "a1")
        a1x = next(c for c in a1["children"] if c["id"] == "a1x")
        check("custom/extra node fields preserved by import (owner/customField/link/color/tags/time/side)",
              a1x.get("owner") == "张三" and a1x.get("customField") == {"level": [1, 2]} and a1x.get("link") == "https://example.com/a1x" and a1x.get("color") == "#0ea5e9" and
              a1.get("tags") == ["重点", "年度"] and next(c for c in before_x["root"]["children"] if c["id"] == "a").get("side") == "top" and
              next(c for c in before_x["root"]["children"] if c["id"] == "e").get("time") == "2025", (a1x, a1))
        extras_ok = True
        for lay in NEW_LAYOUTS:
            set_layout(lay, 420)
            if data() != dict(before_x, layout=lay):
                extras_ok = False
                break
        check("custom fields, time, side hints and relations survive every layout switch byte-for-byte", extras_ok)
        set_layout("fishbone", 420)
        check("switching into fishbone never writes top/bottom hints onto auto bones in document data",
              state()["layout"] == "fishbone" and all(("side" not in n) or n["id"] == "a" for n in data()["root"]["children"]), [(n["id"], n.get("side")) for n in data()["root"]["children"]])

        # smart initial view: branch folding only for legacy layouts
        def make_smart_html(layout: str, out_name: str) -> Path:
            base, n = make_large_fixture()
            base["layout"] = layout
            payload = json.dumps(base, ensure_ascii=False).replace("</", "<\\/")
            html = HTML_PATH.read_text(encoding="utf-8")
            html2, cnt = re.subn(r'(<script type="application/json" id="mindcanvas-data">)[\s\S]*?(</script>)', lambda m: m.group(1) + payload + m.group(2), html, count=1)
            assert cnt == 1
            out = ART / out_name
            out.write_text(html2, encoding="utf-8")
            return out

        smart_files = []
        try:
            for lay in ["org", "timeline", "mindmap"]:
                sp = make_smart_html(lay, f"tmp-smart-{lay}.html")
                smart_files.append(sp)
                c2 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
                spg = c2.new_page()
                serr: list[str] = []
                spg.on("pageerror", lambda e: serr.append(str(e)))
                spg.goto(sp.resolve().as_uri(), wait_until="load")
                spg.wait_for_timeout(1000)
                sst = spg.evaluate("() => ({st: MindCanvas.getState(), n: document.querySelectorAll('#nodes .node').length, data: MindCanvas.getData(), axis: !!document.querySelector('.timeline-axis'), togglesCollapsed: document.querySelectorAll('.toggle.collapsed').length})")
                if lay in ("org", "timeline"):
                    check(f"smart view keeps new layout '{lay}' fully expanded (253 nodes visible, not dirty)",
                          sst["st"]["layout"] == lay and sst["n"] == 253 and sst["st"]["dirty"] is False and sst["togglesCollapsed"] == 0 and (lay != "timeline" or sst["axis"]) and not serr,
                          (sst["st"]["layout"], sst["n"], sst["st"]["dirty"], sst["togglesCollapsed"], serr))
                else:
                    check("smart view still folds top-level branches for mindmap (root + 9 chapters visible)",
                          sst["st"]["layout"] == "mindmap" and sst["n"] == 10 and sst["togglesCollapsed"] == 9 and all(c.get("collapsed") for c in sst["data"]["root"]["children"]),
                          (sst["n"], sst["togglesCollapsed"]))
                c2.close()
        finally:
            for f in smart_files:
                try:
                    f.unlink()
                except OSError:
                    pass

        check("no desktop page errors overall", not errors, errors)
        ctx.close()

        # =====================================================================
        section("12. mobile layout picker & fit (390x844 touch)")
        mctx = browser.new_context(viewport={"width": 390, "height": 844}, offline=True, has_touch=True, is_mobile=True, accept_downloads=True)
        mp = mctx.new_page()
        merrors: list[str] = []
        mp.on("pageerror", lambda e: merrors.append(str(e)))
        mp.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
        mp.wait_for_timeout(900)
        mp.evaluate("(d) => MindCanvas.load(d)", fixture_with_layout("right"))
        mp.wait_for_timeout(220)
        check("mobile hides desktop layout toolbar button, shows more menu button",
              not mp.locator('[data-act="layout"]').is_visible() and mp.locator('[data-act="more"]').is_visible())
        mp.locator('[data-act="more"]').tap()
        mp.wait_for_timeout(180)
        check("mobile more menu provides layout entry", mp.locator("#menu button", has_text="切换布局").count() == 1)
        mp.locator("#menu button", has_text="切换布局").tap()
        mp.wait_for_timeout(220)
        mbox = mp.locator("#layoutPop").bounding_box()
        check("mobile picker opens with 6 preview items and fits 390px viewport",
              mp.locator("#layoutPop").is_visible() and mp.locator("#layoutPop .lay-item").count() == 6 and mbox and mbox["x"] >= 0 and mbox["y"] >= 0 and mbox["x"] + mbox["width"] <= 390 and mbox["y"] + mbox["height"] <= 844,
              mbox)
        mp.screenshot(path=str(ART / "layouts-mobile-picker.png"))
        mp.locator('#layoutPop .lay-item[data-layout="fishbone"]').tap()
        mp.wait_for_timeout(560)
        mst = mp.evaluate("() => MindCanvas.getState()")
        mg = mp.evaluate(GEO_JS)
        check("mobile picker switches to fishbone, closes picker and auto-fits all 19 nodes",
              mst["layout"] == "fishbone" and not mp.locator("#layoutPop").is_visible() and len(mg["nodes"]) == 19 and
              all(n["cr"][0] >= -2 and n["cr"][1] >= -2 and n["cr"][2] <= 392 and n["cr"][3] <= 846 for n in mg["nodes"]) and
              mp.evaluate("() => document.getElementById('layoutName').textContent") == SHORT["fishbone"] and
              any("fish-spine" in e["cls"] for e in mg["edges"]),
              (mst["layout"], mst["view"], len(mg["nodes"])))
        mp.screenshot(path=str(ART / "layouts-mobile-fishbone.png"))
        mp.locator('[data-act="more"]').tap()
        mp.wait_for_timeout(160)
        mp.locator("#menu button", has_text="切换布局").tap()
        mp.wait_for_timeout(200)
        check("mobile reopened picker marks fishbone active", mp.evaluate("() => [...document.querySelectorAll('#layoutPop .lay-item.on')].map(b => b.dataset.layout)") == ["fishbone"] and mp.locator("#layoutPop").bounding_box()["y"] + mp.locator("#layoutPop").bounding_box()["height"] <= 844)
        mp.locator('#layoutPop .lay-item[data-layout="timeline"]').tap()
        mp.wait_for_timeout(560)
        mt = mp.evaluate(GEO_JS)
        check("mobile switching to timeline fits and shows axis & time pills",
              mp.evaluate("() => MindCanvas.getState().layout") == "timeline" and any("timeline-axis" in e["cls"] for e in mt["edges"]) and mt["pillTexts"] == ["2024 Q1", "2024 Q2", "03", "04", "2025"] and
              all(n["cr"][0] >= -2 and n["cr"][1] >= -2 and n["cr"][2] <= 392 and n["cr"][3] <= 846 for n in mt["nodes"]))
        mp.screenshot(path=str(ART / "layouts-mobile-timeline.png"))
        check("no mobile page errors", not merrors, merrors)
        mctx.close()

        browser.close()

    passed = sum(1 for _n, ok, _d in checks if ok)
    failed = len(checks) - passed
    if failed:
        print("\nFAILED CHECKS:")
        for n, ok, d in checks:
            if not ok:
                print(f"  - {n}  [{d}]")
    print(f"\nLAYOUTS RESULT: {passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
