#!/usr/bin/env python3
"""Static data & packaging checks for the default observability MindCanvas bundle.

Verifies, without launching a browser:
  1. The canonical default JSON exists, parses, and has no unresolved $ref/$refDir.
  2. The merged/build output matches the JSON on disk and the JSON embedded in
     ``mindcanvas.html`` (build.py --check contract).
  3. Dataset invariants: 40 nodes with unique IDs, every node has a note,
     9,542 note characters in total, 5 real relations, no U+FFFD replacement characters.
  4. ``mindcanvas.html`` is self-contained: inline KaTeX CSS/JS, no external
     scripts, stylesheets, images, iframes, @import or remote url()s.

Usage:
    python -X utf8 tests/validate_data.py
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import build  # noqa: E402

SRC = ROOT / "tech-mindmap.mindmap.json"
MERGED = ROOT / "tech-mindmap.mindmap.json"
HTML = ROOT / "mindcanvas.html"
EXPECTED_NODES = 40
EXPECTED_NOTE_CHARS = 9542
EXPECTED_TOP_KEYS = ["format", "version", "meta", "layout", "root", "relations"]
EXPECTED_TITLE = "可观测性工程实践：指标、日志、链路与 SLO"
EXPECTED_RELATIONS = [
    ("rel-sampling", "s1-p3", "s4-1"),
    ("rel-golden-span", "s2-2", "s4-4"),
    ("rel-retry-trace", "s3-e3", "s4-2"),
    ("rel-burn-runbook", "s5-2", "s7-2"),
    ("rel-dashboard-slo", "s8", "s5-1"),
]

checks = 0
failures: list[str] = []


def ok(cond: bool, msg: str) -> None:
    global checks
    checks += 1
    if not cond:
        failures.append(msg)
        print(f"  FAIL  {msg}")
    else:
        print(f"  ok    {msg}")


class ScriptCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.scripts: list[dict] = []
        self._cur: dict | None = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "script":
            self._cur = {"attrs": {k.lower(): (v or "") for k, v in attrs}, "text": ""}

    def handle_data(self, data):
        if self._cur is not None:
            self._cur["text"] += data

    def handle_endtag(self, tag):
        if tag.lower() == "script" and self._cur is not None:
            self.scripts.append(self._cur)
            self._cur = None


def parse_scripts(html: str) -> list[dict]:
    parser = ScriptCollector()
    parser.feed(html)
    parser.close()
    return parser.scripts


def strip_tree(node: dict) -> dict:
    return {
        "id": node["id"],
        "text": node["text"],
        "note": node.get("note"),
        "children": [strip_tree(c) for c in node.get("children", [])],
    }


def main() -> int:
    print("== 1. source JSON ==")
    ok(SRC.is_file(), f"default source exists: {SRC.name}")
    raw = SRC.read_text(encoding="utf-8")
    try:
        src_doc = json.loads(raw)
        parse_err = ""
    except Exception as exc:  # noqa: BLE001
        src_doc, parse_err = None, str(exc)
    ok(not parse_err, f"source JSON parses {parse_err}")
    if src_doc is None:
        return report()
    leftover = build.find_refs(src_doc)
    ok(not leftover, f"no unresolved $ref/$refDir keys {leftover[:3]}")
    ok(list(src_doc.keys()) == EXPECTED_TOP_KEYS, f"top-level keys are {EXPECTED_TOP_KEYS}, got {list(src_doc.keys())}")
    ok(src_doc.get("format") == "mindcanvas" and str(src_doc.get("version")) == "1.0", "format/version are mindcanvas/1.0")
    ok(src_doc.get("meta", {}).get("title") == EXPECTED_TITLE, "meta.title matches default document")

    print("== 2. merge/build & embedded JSON consistency ==")
    try:
        merged_doc, merged_text, compact = build.merge_source(SRC)
        merge_err = ""
    except Exception as exc:  # noqa: BLE001
        merged_doc, merged_text, compact, merge_err = None, "", "", str(exc)
    ok(not merge_err, f"build merge produces output {merge_err}")
    if merged_doc is None:
        return report()
    ok(build.find_refs(merged_doc) == [], "merged doc has no residual $ref/$refDir keys")
    merged_disk = MERGED.read_text(encoding="utf-8")
    ok(merged_disk == merged_text, f"{MERGED.name} equals fresh build output")
    disk_doc = json.loads(merged_disk)
    disk_rels = disk_doc.get("relations")
    ok(isinstance(disk_rels, list) and [(r.get("id"), r.get("from"), r.get("to")) for r in disk_rels] == EXPECTED_RELATIONS,
       f"merged doc has the 5 expected top-level relations, got {disk_rels if not isinstance(disk_rels, list) else len(disk_rels)}")

    html = HTML.read_text(encoding="utf-8")
    scripts = parse_scripts(html)
    data_scripts = [s for s in scripts if s["attrs"].get("id") == "mindcanvas-data"]
    ok(len(data_scripts) == 1, f"HTML contains exactly one mindcanvas-data script, got {len(data_scripts)}")
    embedded_raw = data_scripts[0]["text"] if data_scripts else ""
    try:
        embedded_doc = json.loads(embedded_raw)
        emb_err = ""
    except Exception as exc:  # noqa: BLE001
        embedded_doc, emb_err = None, str(exc)
    ok(not emb_err, f"embedded JSON parses {emb_err}")
    ok(embedded_doc == disk_doc, "embedded JSON equals merged JSON (semantic)")
    ok(embedded_raw == compact.replace("</", "<\\/"), "embedded JSON is canonical build output (with </ escaped)")
    ok(data_scripts and data_scripts[0]["attrs"].get("type") == "application/json", "mindcanvas-data has type=application/json")

    print("== 3. dataset invariants ==")
    nodes: list[tuple[dict, int]] = []

    def collect(n, depth=0):
        nodes.append((n, depth))
        for c in n.get("children", []):
            collect(c, depth + 1)

    collect(disk_doc["root"])
    ids = [n.get("id") for n, _ in nodes]
    dupes = [k for k, v in Counter(ids).items() if v > 1]
    ok(len(nodes) == EXPECTED_NODES, f"node count is {EXPECTED_NODES}, got {len(nodes)}")
    ok(not dupes, f"node IDs are unique {dupes[:5]}")
    ok(all(isinstance(i, str) and i for i in ids), "every node has a non-empty string id")
    texts = [n.get("text") for n, _ in nodes]
    ok(all(isinstance(t, str) and t.strip() for t in texts), "every node has non-empty text")
    ok(all(isinstance(n.get("children", []), list) for n, _ in nodes), "children are arrays everywhere")
    with_note = [n for n, _ in nodes if isinstance(n.get("note"), str) and n["note"].strip()]
    note_chars = sum(len(n.get("note", "")) for n, _ in nodes)
    ok(len(with_note) == EXPECTED_NODES, f"all {EXPECTED_NODES} nodes have notes, got {len(with_note)}")
    ok(note_chars == EXPECTED_NOTE_CHARS, f"total note characters = {EXPECTED_NOTE_CHARS}, got {note_chars}")
    all_notes = "\n".join(n.get("note", "") for n, _ in nodes)
    ok("\ufffd" not in merged_text and "\ufffd" not in html, "no U+FFFD replacement characters in merged JSON or HTML")
    ok("<script" not in all_notes.lower() and "javascript:" not in all_notes.lower(), "notes contain no raw <script> or javascript: text")
    ok(merged_doc.get("root", {}).get("id") == "root", "root node id is 'root'")
    top = disk_doc["root"].get("children", [])
    ok(len(top) == 9, f"root has 9 top-level chapters, got {len(top)}")
    id_set = set(ids)
    ok(all(r.get("from") in id_set and r.get("to") in id_set and isinstance(r.get("label"), str) and r["label"].strip() for r in disk_rels),
       "every relation endpoint exists and has a non-empty label")
    tagged = [n for n, _ in nodes if isinstance(n.get("tags"), list) and n["tags"]]
    ok(len(tagged) >= 12, f"at least 12 nodes carry tags for tag-rendering coverage, got {len(tagged)}")
    ok(json.dumps(strip_tree(embedded_doc["root"]), ensure_ascii=False, sort_keys=True)
       == json.dumps(strip_tree(disk_doc["root"]), ensure_ascii=False, sort_keys=True),
       "embedded and merged trees (id/text/note/children) are identical")

    print("== 4. self-contained HTML / offline assets ==")
    ok('id="katex-css"' in html and 'id="katex-js"' in html, "inline KaTeX CSS and JS blocks exist")
    kcss = re.search(r'<style id="katex-css">([\s\S]*?)</style>', html)
    kjs = re.search(r'<script id="katex-js">([\s\S]*?)</script>', html)
    ok(kcss is not None and len(kcss.group(1)) > 100000, "KaTeX CSS inline block is non-trivial")
    ok(kjs is not None and len(kjs.group(1)) > 100000, "KaTeX JS inline block is non-trivial")
    ok("data:font/woff2;base64," in (kcss.group(1) if kcss else ""), "KaTeX fonts are inlined as data: URIs")
    ok(not re.search(r"url\(fonts/", kcss.group(1) if kcss else ""), "no relative KaTeX font URLs remain")

    html_no_data = html.replace(embedded_raw, "") if embedded_raw else html
    ok(not re.search(r"<script\b[^>]*\bsrc\s*=", html_no_data, re.I), "no <script src=...> tags")
    ok(not re.search(r"<link\b[^>]*\bhref\s*=", html_no_data, re.I), "no <link href=...> tags")
    ok(not re.search(r"<(?:img|iframe|audio|video|source|embed|object)\b[^>]*\b(?:src|data)\s*=\s*['\"]?https?:", html_no_data, re.I), "no remote media/iframe tags")
    ok(not re.search(r"@import\s+(?:url\()?\s*['\"]?https?:", html_no_data, re.I), "no remote CSS @import")
    ok(not re.search(r"url\(\s*['\"]?https?:", html_no_data, re.I), "no remote CSS url(http...)")
    ok("cdn.jsdelivr.net" not in html_no_data.lower(), "no jsDelivr CDN references remain in HTML markup/CSS")
    ok(not re.search(r"<script[^>]+type=\"application/json\"[^>]*>[^<]*<script", html_no_data, re.I), "data script is not broken by literal </script>")
    ids = [s["attrs"].get("id", "(inline)") for s in scripts]
    ok(len(scripts) == 3, f"exactly 3 real script elements (katex, data, app), got {len(scripts)}: {ids}")
    ok(ids.count("katex-js") == 1 and ids.count("mindcanvas-data") == 1, "script IDs are katex-js + mindcanvas-data + app")
    app_script = [s for s in scripts if s["attrs"].get("id") not in ("katex-js", "mindcanvas-data")]
    app_text = app_script[0]["text"] if app_script else ""
    ok("</script" not in app_text.lower(), "app script body contains no literal closing script tag")
    ok("window.MindCanvas = {" in app_text and "version: '2.0'" in app_text, "app exposes MindCanvas v2 API")
    for name in ("window.MindCanvas", "buildExportHTML", "sanitizeSvg", "safeHref", "applySmartView", "offerDraftRecovery"):
        ok(name in app_text, f"app script defines/uses {name}")
    return report()


def report() -> int:
    print(f"\n{checks - len(failures)}/{checks} checks passed")
    if failures:
        print("FAILURES:")
        for f in failures:
            print(" -", f)
        return 1
    print("ALL DATA CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
