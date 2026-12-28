#!/usr/bin/env python3
"""Browser tests for offline PDF / DOCX document import and legacy import formats.

Opens the real ``mindcanvas.html`` (offline ``file://`` context) with vendored
PDF.js / Mammoth.js inlined, then exercises real fixture files for preview,
confirmation, cancellation, limits and error handling, plus regressions for
JSON / Markdown / TXT / OPML / XML import and a mobile dark-theme preview.

Usage:
    python -X utf8 tests/import_documents.py
    python -X utf8 tests/import_documents.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/import_documents.py

Exit code 0 means every check passed.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
FIX = ROOT / "tests" / "fixtures" / "import"
ART = ROOT / "tests" / "artifacts"
DEFAULT_TITLE = "可观测性工程实践：指标、日志、链路与 SLO"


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


def canon(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True)


def walk_nodes(node: dict):
    yield node
    for ch in node.get("children", []) or []:
        yield from walk_nodes(ch)


def tree_stats(data: dict) -> dict:
    nodes = list(walk_nodes(data["root"]))
    notes = [n["note"] for n in nodes if isinstance(n.get("note"), str) and n["note"].strip()]
    return {
        "nodes": len(nodes),
        "notes": len(notes),
        "chars": sum(len(x) for x in notes),
        "maxNote": max((len(x) for x in notes), default=0),
    }


def find_node(data: dict, text: str) -> dict | None:
    for n in walk_nodes(data["root"]):
        if n.get("text") == text:
            return n
    return None


def child_titles(node: dict | None) -> list[str]:
    return [c.get("text") for c in (node or {}).get("children", []) or []]


def parse_stats(text: str) -> tuple[int, int, int] | None:
    m = re.search(r"共\s*([\d,]+)\s*个节点\s*·\s*([\d,]+)\s*条备注\s*·\s*([\d,]+)\s*字符", text or "")
    if not m:
        return None
    return tuple(int(x.replace(",", "")) for x in m.groups())  # type: ignore[return-value]


def rgb_luma(value: str) -> float:
    m = re.match(r"rgba?\((\d+),\s*(\d+),\s*(\d+)", value or "")
    if not m:
        return -1.0
    r, g, b = (int(x) for x in m.groups())
    return 0.299 * r + 0.587 * g + 0.114 * b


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

    def check(name: str, cond: bool, detail: object = "") -> None:
        checks.append((name, bool(cond), str(detail)))
        print(("  ok    " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))

    def clear_toast(page) -> None:
        page.evaluate("() => { const t = document.getElementById('toast'); t.className = ''; t.textContent = ''; }")

    def wait_toast(page, substr: str, err: bool | None = False, timeout: int = 15000) -> str:
        page.wait_for_function(
            """({s, err}) => {
                const t = document.getElementById('toast');
                if (!t.classList.contains('show') || !t.textContent.includes(s)) return false;
                if (err === true) return t.classList.contains('err');
                if (err === false) return !t.classList.contains('err');
                return true;
            }""",
            arg={"s": substr, "err": err},
            timeout=timeout,
        )
        return page.locator("#toast").text_content() or ""

    def wait_preview(page, timeout: int = 30000) -> None:
        page.wait_for_function(
            """() => {
                const m = document.getElementById('importModal');
                const c = document.getElementById('imConfirm');
                return !!m && !m.hidden && !!c && !c.disabled;
            }""",
            timeout=timeout,
        )

    def preview_info(page) -> dict:
        return page.evaluate(
            """() => {
                const optC = document.querySelector('#imPdfMode option[value="chapter"]');
                const modal = document.getElementById('importModal');
                return {
                    modalHidden: modal.hidden,
                    ariaRole: modal.getAttribute('role'),
                    ariaModal: modal.getAttribute('aria-modal'),
                    ariaLabelledby: modal.getAttribute('aria-labelledby'),
                    title: document.getElementById('imTitle').textContent,
                    meta: document.getElementById('imMeta').textContent,
                    stats: document.getElementById('imStats').textContent,
                    warn: [...document.querySelectorAll('#imWarn li')].map(li => li.textContent),
                    warnHidden: document.getElementById('imWarn').hidden,
                    note: document.getElementById('imModeNote').textContent,
                    mode: document.getElementById('imPdfMode').value,
                    chapterDisabled: !!optC && optC.disabled,
                    toolsHidden: document.getElementById('imTools').hidden,
                    confirmDisabled: document.getElementById('imConfirm').disabled,
                    cancelText: document.getElementById('imCancel').textContent,
                    confirmText: document.getElementById('imConfirm').textContent,
                    rows: [...document.querySelectorAll('#imBody .im-row')].map(r => ({
                        paddingLeft: r.style.paddingLeft,
                        title: r.querySelector('.im-row-title') ? r.querySelector('.im-row-title').textContent : '',
                        note: r.querySelector('.im-row-note') ? r.querySelector('.im-row-note').textContent : ''
                    })),
                    more: document.querySelector('#imBody .im-more') ? document.querySelector('#imBody .im-more').textContent : ''
                };
            }"""
        )

    def click_confirm(page) -> None:
        page.locator("#imConfirm").click()
        page.wait_for_function("() => document.getElementById('importModal').hidden", timeout=20000)
        page.wait_for_timeout(350)

    def import_file(page, path: Path, mode: str | None = None, confirm: bool = True) -> dict:
        page.locator("#fileInput").set_input_files(str(path))
        wait_preview(page)
        if mode:
            page.select_option("#imPdfMode", mode)
            page.wait_for_timeout(120)
            wait_preview(page)
        info = preview_info(page)
        if confirm:
            click_confirm(page)
            info["confirmed"] = True
        else:
            info["confirmed"] = False
        return info

    def expect_error(page, source: Path | dict, name: str, substrs: list[str], requires_import_prefix: bool = True) -> str:
        clear_toast(page)
        before = canon(page.evaluate("() => MindCanvas.getData()"))
        if isinstance(source, dict):
            page.locator("#fileInput").set_input_files(source)
        else:
            page.locator("#fileInput").set_input_files(str(source))
        text = wait_toast(page, substrs[0], err=True)
        all_ok = all(s in text for s in substrs)
        if requires_import_prefix:
            all_ok = all_ok and text.startswith("导入失败：")
        check(f"{name}: clear error toast", all_ok, text)
        page.wait_for_function("() => document.getElementById('importModal').hidden", timeout=5000)
        page.wait_for_timeout(150)
        check(f"{name}: current knowledge base unchanged", canon(page.evaluate("() => MindCanvas.getData()")) == before)
        return text

    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)
        context = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
        page.wait_for_timeout(1200)

        # ------------------------------------------------------------------
        # 1. Offline loader / baseline
        # ------------------------------------------------------------------
        print("== 1. offline loaders & baseline ==")
        env = page.evaluate(
            """() => ({
                title: document.title,
                dataTitle: MindCanvas.getData().meta.title,
                version: MindCanvas.version,
                katex: window.katex ? window.katex.version : null,
                scripts: document.querySelectorAll('script').length,
                pdfLib: !!(window.pdfjsLib && typeof window.pdfjsLib.getDocument === 'function'),
                pdfWorker: !!window.pdfjsWorker,
                mammoth: !!(window.mammoth && typeof window.mammoth.convertToHtml === 'function'),
                accept: document.getElementById('fileInput').accept,
                modalHidden: document.getElementById('importModal').hidden,
                modalRole: document.getElementById('importModal').getAttribute('role'),
                modalAriaModal: document.getElementById('importModal').getAttribute('aria-modal'),
                modalLabelledby: document.getElementById('importModal').getAttribute('aria-labelledby')
            })"""
        )
        baseline = page.evaluate("() => MindCanvas.getData()")
        baseline_key = canon(baseline)
        check("default document loads offline", env["dataTitle"] == DEFAULT_TITLE and env["version"] == "2.0", env)
        check("KaTeX still loaded offline", env["katex"] == "0.16.11", env["katex"])
        check("single-file runtime still has exactly 3 script elements", env["scripts"] == 3, env["scripts"])
        check("vendored PDF.js and fake worker are available offline", env["pdfLib"] and env["pdfWorker"], env)
        check("vendored Mammoth.js is available offline", env["mammoth"], env)
        accept = env["accept"] or ""
        check("file picker accepts PDF / DOCX / DOC", all(x in accept for x in (".pdf", ".docx", ".doc")), accept)
        check(
            "import dialog has accessible dialog semantics and starts hidden",
            env["modalHidden"] and env["modalRole"] == "dialog" and env["modalAriaModal"] == "true" and env["modalLabelledby"] == "imTitle",
            env,
        )
        check("import preview UI starts hidden", env["modalHidden"])

        # ------------------------------------------------------------------
        # 2. Real PDF import: chapter mode + page mode + fallback
        # ------------------------------------------------------------------
        print("== 2. real PDF import ==")
        page.locator("#fileInput").set_input_files(str(FIX / "sample_document.pdf"))
        wait_preview(page)
        pv = preview_info(page)
        stats = parse_stats(pv["stats"])
        row_titles = [r["title"] for r in pv["rows"]]
        row_pl = {r["title"]: r["paddingLeft"] for r in pv["rows"]}
        row_notes = {r["title"]: r["note"] for r in pv["rows"]}
        check("PDF preview opens with filename", "sample_document.pdf" in pv["title"], pv["title"])
        check("PDF preview meta reports 2 pages", "共 2 页" in pv["meta"], pv["meta"])
        check("PDF tools/mode selector are shown", not pv["toolsHidden"] and pv["mode"] == "chapter" and not pv["chapterDisabled"], pv)
        check("PDF chapter preview has 8 nodes / 5 notes", stats is not None and stats[0] == 8 and stats[1] == 5, stats)
        expected_pdf_titles = [
            "sample_document",
            "年度技术报告：可观测性 & AI",
            "第一章 概述",
            "1.1 背景与目标",
            "第二章 架构设计",
            "2.1 数据采集",
            "2.2 告警与响应",
            "第三章 结论",
        ]
        check("PDF chapter preview structure matches headings", row_titles == expected_pdf_titles, row_titles)
        check(
            "PDF chapter preview shows nesting indentation",
            row_pl.get("第一章 概述") == "14px" and row_pl.get("1.1 背景与目标") == "28px",
            row_pl,
        )
        check(
            "PDF preview note preserves Chinese & special characters",
            all(s in row_notes.get("第一章 概述", "") for s in ("99.95%", "<tag>", "→ αβγ ① ② ± § € 100%")),
            row_notes.get("第一章 概述", ""),
        )
        check("PDF preview has no warnings for clean sample", pv["warn"] == [] and pv["warnHidden"], pv["warn"])
        check("preview shows confirm and cancel buttons", pv["confirmText"] == "确认导入" and pv["cancelText"] == "取消" and not pv["confirmDisabled"], pv)
        check("dialog semantics are preserved while preview is open", pv["ariaRole"] == "dialog" and pv["ariaModal"] == "true", pv)
        check("knowledge base is untouched before confirmation", canon(page.evaluate("() => MindCanvas.getData()")) == baseline_key)
        page.wait_for_timeout(150)
        page.screenshot(path=str(ART / "import-preview-desktop.png"))
        click_confirm(page)

        pdf_data = page.evaluate("() => MindCanvas.getData()")
        pdf_root = pdf_data["root"]
        pdf_top = pdf_root["children"]
        check("PDF chapter import replaces document title", pdf_data["meta"]["title"] == "sample_document" and pdf_root["text"] == "sample_document", pdf_data["meta"])
        check(
            "PDF chapter import preserves top-level chapters",
            [c["text"] for c in pdf_top] == ["年度技术报告：可观测性 & AI", "第一章 概述", "第二章 架构设计", "第三章 结论"],
            [c["text"] for c in pdf_top],
        )
        n_ch1 = find_node(pdf_data, "第一章 概述")
        n_11 = find_node(pdf_data, "1.1 背景与目标")
        n_ch2 = find_node(pdf_data, "第二章 架构设计")
        n_21 = find_node(pdf_data, "2.1 数据采集")
        n_ch3 = find_node(pdf_data, "第三章 结论")
        check("PDF chapter 1 contains nested 1.1 heading", child_titles(n_ch1) == ["1.1 背景与目标"], child_titles(n_ch1))
        check("PDF chapter 2 contains 2.1 and 2.2 headings", child_titles(n_ch2) == ["2.1 数据采集", "2.2 告警与响应"], child_titles(n_ch2))
        ch1_note = (n_ch1 or {}).get("note", "")
        check(
            "PDF chapter note keeps paragraph text and metrics",
            "本报告总结平台在 2026 年的稳定性建设与可观测性实践" in ch1_note and "可用性目标为 99.95%，P99 延迟 < 200ms" in ch1_note and "通过统一指标" not in ch1_note,
            ch1_note,
        )
        special_line = '<tag> & "双引号" \'单引号\' → αβγ ① ② ± § € 100%。'
        check("PDF chapter note preserves special characters exactly", special_line in ch1_note, ch1_note)
        check("PDF chapter note keeps paragraph breaks", len([x for x in ch1_note.split("\n\n") if x.strip()]) >= 2, ch1_note)
        check("PDF subsection 1.1 note receives its body", "通过统一指标、日志与链路数据" in (n_11 or {}).get("note", ""), (n_11 or {}).get("note", ""))
        n21_note = (n_21 or {}).get("note", "")
        n21_paras = [x.strip() for x in n21_note.split("\n\n") if x.strip()]
        bullets = [re.sub(r"^[•∙·▪◦]\s*", "", x) for x in n21_paras if re.match(r"^[•∙·▪◦]\s*", x)]
        check(
            "PDF bullet lines are separated into paragraphs",
            len(bullets) == 3 and set(bullets) == {"指标：Prometheus 兼容接口", "日志：结构化 JSON 与检索索引", "链路：TraceID 跨服务传播"},
            bullets,
        )
        check(
            "PDF final chapter keeps English text and em dash",
            "The quick brown fox jumps over the lazy dog. Version 2.0 — ready!" in (n_ch3 or {}).get("note", ""),
            (n_ch3 or {}).get("note", ""),
        )
        check("PDF import does not mark document dirty", page.evaluate("() => MindCanvas.getState().dirty") is False)

        # Page mode on the same real PDF
        page.locator("#fileInput").set_input_files(str(FIX / "sample_document.pdf"))
        wait_preview(page)
        page.select_option("#imPdfMode", "page")
        page.wait_for_timeout(150)
        wait_preview(page)
        pv_page = preview_info(page)
        stats_page = parse_stats(pv_page["stats"])
        check("PDF mode switch updates preview to page mode", pv_page["mode"] == "page" and "每个有文本的页面生成一个节点" in pv_page["note"], pv_page)
        check("PDF page preview has root + 2 page nodes", [r["title"] for r in pv_page["rows"]] == ["sample_document", "第 1 页", "第 2 页"] and stats_page is not None and stats_page[0] == 3, pv_page["rows"])
        click_confirm(page)
        page_data = page.evaluate("() => MindCanvas.getData()")
        page_root = page_data["root"]
        check("PDF page import creates two page nodes", child_titles(page_root) == ["第 1 页", "第 2 页"], child_titles(page_root))
        p1 = find_node(page_data, "第 1 页") or {}
        p2 = find_node(page_data, "第 2 页") or {}
        p1_note = p1.get("note", "")
        p2_note = p2.get("note", "")
        p1_paras = [x.strip() for x in p1_note.split("\n\n") if x.strip()]
        p2_paras = [x.strip() for x in p2_note.split("\n\n") if x.strip()]
        check(
            "PDF page 1 keeps headings separated from body paragraphs",
            "年度技术报告：可观测性 & AI" in p1_paras
            and "第一章 概述" in p1_paras
            and "1.1 背景与目标" in p1_paras
            and any(x.startswith("本报告总结平台在 2026 年") for x in p1_paras)
            and not any(x.startswith("第一章 概述本报告") for x in p1_paras),
            p1_paras[:6],
        )
        check(
            "PDF page 1 keeps special characters and bullets separated",
            any(special_line in x for x in p1_paras)
            and len([x for x in p1_paras if re.match(r"^[•∙·▪◦]\s*", x)]) == 3,
            p1_paras,
        )
        check(
            "PDF page 2 keeps headings, Chinese and English paragraphs separate",
            "2.2 告警与响应" in p2_paras
            and "第三章 结论" in p2_paras
            and any(x.startswith("The quick brown fox") for x in p2_paras)
            and not any(x.startswith("第三章 结论持续验证") for x in p2_paras),
            p2_paras,
        )
        check("PDF page import clean/dirty state resets", page.evaluate("() => MindCanvas.getState().dirty") is False)

        # PDF without headings automatically falls back to page mode
        pv_fallback = import_file(page, FIX / "plain_no_headings.pdf", confirm=False)
        stats_fb = parse_stats(pv_fallback["stats"])
        check(
            "PDF without headings auto-falls back to page mode",
            pv_fallback["mode"] == "page" and "自动改为按页面生成" in pv_fallback["note"] and pv_fallback["chapterDisabled"],
            pv_fallback,
        )
        check("fallback page preview has 3 nodes", stats_fb is not None and stats_fb[0] == 3, pv_fallback["stats"])
        click_confirm(page)
        fb_data = page.evaluate("() => MindCanvas.getData()")
        check("fallback PDF imports page nodes", child_titles(fb_data["root"]) == ["第 1 页", "第 2 页"], child_titles(fb_data["root"]))
        fb_p1 = (find_node(fb_data, "第 1 页") or {}).get("note", "")
        check("fallback page note keeps both body paragraphs", "这是一个没有标题的普通段落，使用相同字号。" in fb_p1 and "第二段正文继续说明导入时的回退行为。" in fb_p1, fb_p1)

        # ------------------------------------------------------------------
        # 3. Real DOCX import: hierarchy, paragraphs, lists, tables, nested lists
        # ------------------------------------------------------------------
        print("== 3. real DOCX import ==")
        pv_docx = import_file(page, FIX / "sample_document.docx", confirm=False)
        stats_docx = parse_stats(pv_docx["stats"])
        rows_docx = {r["title"]: r for r in pv_docx["rows"]}
        row_titles_docx = [r["title"] for r in pv_docx["rows"]]
        check("DOCX preview shows rebuild metadata", "已按标题层级、段落与列表重建结构" in pv_docx["meta"], pv_docx["meta"])
        check("DOCX preview hides PDF-only mode tools and has no warnings", pv_docx["toolsHidden"] and pv_docx["warn"] == [], pv_docx)
        check("DOCX preview has 14 nodes / 5 notes", stats_docx is not None and stats_docx[0] == 14 and stats_docx[1] == 5, stats_docx)
        check(
            "DOCX preview shows heading hierarchy indentation",
            rows_docx.get("项目方案：知识库导入", {}).get("paddingLeft") == "14px"
            and rows_docx.get("1. 背景", {}).get("paddingLeft") == "28px"
            and rows_docx.get("1.1 目标", {}).get("paddingLeft") == "42px"
            and rows_docx.get("无序列表：", {}).get("paddingLeft") == "56px"
            and rows_docx.get("1.2 验收", {}).get("paddingLeft") == "42px",
            {k: v.get("paddingLeft") for k, v in rows_docx.items()},
        )
        check(
            "DOCX preview lists headings, paragraphs and list nodes",
            "项目方案：知识库导入" in row_titles_docx
            and "1. 背景" in row_titles_docx
            and "1.1 目标" in row_titles_docx
            and "第一项：PDF 文本提取与章节识别" in row_titles_docx
            and "1.2 验收" in row_titles_docx
            and "真实 PDF / DOCX 文件测试" in row_titles_docx,
            row_titles_docx,
        )
        click_confirm(page)
        docx_data = page.evaluate("() => MindCanvas.getData()")
        root_docx = docx_data["root"]
        top_docx = root_docx["children"]
        check("DOCX import root title comes from filename", docx_data["meta"]["title"] == "sample_document" and root_docx["text"] == "sample_document", docx_data["meta"])
        check("DOCX top-level heading becomes first child", child_titles(root_docx) == ["项目方案：知识库导入"], child_titles(root_docx))
        h1 = find_node(docx_data, "项目方案：知识库导入") or {}
        check("DOCX H2 headings nest under H1", child_titles(h1) == ["1. 背景", "2. 后续计划"], child_titles(h1))
        check(
            "DOCX H1 note keeps paragraph with Chinese + special characters",
            "这是第一章的普通段落，包含中文、English、数字 2026 以及特殊字符 <>&\"'。" in h1.get("note", ""),
            h1.get("note", ""),
        )
        n_bg = find_node(docx_data, "1. 背景") or {}
        n_goal = find_node(docx_data, "1.1 目标") or {}
        n_accept = find_node(docx_data, "1.2 验收") or {}
        n_next = find_node(docx_data, "2. 后续计划") or {}
        check("DOCX H3 headings nest under H2", child_titles(n_bg) == ["1.1 目标", "1.2 验收"], child_titles(n_bg))
        bg_note = n_bg.get("note", "")
        check(
            "DOCX paragraphs are appended to the current heading note with breaks",
            "第一段：支持 PDF 与 Word 文档导入，并在写入前预览文档结构。" in bg_note
            and "第二段：保留标题层级、段落和列表；导入失败不会覆盖当前知识库。" in bg_note
            and len([x for x in bg_note.split("\n\n") if x.strip()]) == 2,
            bg_note,
        )
        check("DOCX paragraph under H3 is kept", "子标题下的段落：局部解析，离线优先。" in n_goal.get("note", ""), n_goal.get("note", ""))
        check(
            "DOCX bullet list becomes child nodes in order",
            child_titles(n_goal) == ["无序列表：", "第一项：PDF 文本提取与章节识别", "嵌套项 A：按页面或章节生成节点", "嵌套项 B：长文档节点数量限制", "第二项：DOCX 标题层级与列表"],
            child_titles(n_goal),
        )
        check(
            "DOCX numbered list becomes child nodes in order",
            child_titles(n_accept) == ["有序列表：", "真实 PDF / DOCX 文件测试", "取消导入、空文件、损坏文件与加密文件提示"],
            child_titles(n_accept),
        )
        check("DOCX table is kept as note rows", "格式 | 支持\nPDF | 是" in n_accept.get("note", ""), n_accept.get("note", ""))
        check("DOCX final section paragraph is kept", "持续优化章节识别准确率，并评估 OCR 能力的可行性。" in n_next.get("note", ""), n_next.get("note", ""))
        all_docx_text = "\n".join((n.get("text") or "") + "\n" + (n.get("note") or "") for n in walk_nodes(docx_data["root"]))
        check("DOCX import decodes HTML entities instead of leaking them", "&lt;" not in all_docx_text and "&amp;" not in all_docx_text)
        check("DOCX import does not mark document dirty", page.evaluate("() => MindCanvas.getState().dirty") is False)

        # Nested lists with genuine multi-level numbering
        pv_nested = import_file(page, FIX / "nested_lists.docx", confirm=False)
        nested_rows = [(r["title"], r["paddingLeft"]) for r in pv_nested["rows"]]
        check(
            "DOCX nested list preview shows 3 levels of indentation",
            nested_rows
            == [
                ("nested_lists", "0px"),
                ("嵌套列表测试", "14px"),
                ("根列表项", "28px"),
                ("子列表项 A：按页面或章节生成节点", "42px"),
                ("子列表项 B：含特殊字符 <>&\"' 与中文", "42px"),
                ("子子项 A1：三级嵌套", "56px"),
                ("根列表项 2", "28px"),
                ("步骤一", "28px"),
                ("子步骤 1.1", "42px"),
                ("步骤二", "28px"),
            ],
            nested_rows,
        )
        click_confirm(page)
        nested_data = page.evaluate("() => MindCanvas.getData()")
        n_top = find_node(nested_data, "嵌套列表测试") or {}
        n_root_item = find_node(nested_data, "根列表项") or {}
        n_child_b = find_node(nested_data, "子列表项 B：含特殊字符 <>&\"' 与中文") or {}
        n_step = find_node(nested_data, "步骤一") or {}
        check("DOCX nested list heading note keeps intro paragraph", "下面验证真实的多级列表结构：" in n_top.get("note", ""), n_top.get("note", ""))
        check(
            "DOCX nested bullet list rebuilds child hierarchy",
            child_titles(n_top) == ["根列表项", "根列表项 2", "步骤一", "步骤二"]
            and child_titles(n_root_item) == ["子列表项 A：按页面或章节生成节点", "子列表项 B：含特殊字符 <>&\"' 与中文"]
            and child_titles(n_child_b) == ["子子项 A1：三级嵌套"],
            (child_titles(n_top), child_titles(n_root_item), child_titles(n_child_b)),
        )
        check("DOCX nested numbered list rebuilds child hierarchy", child_titles(n_step) == ["子步骤 1.1"], child_titles(n_step))
        check("DOCX nested list preserves special characters", find_node(nested_data, "子列表项 B：含特殊字符 <>&\"' 与中文") is not None)

        # ------------------------------------------------------------------
        # 4. Long documents / limits (pages, nodes, per-note and total budgets)
        # ------------------------------------------------------------------
        print("== 4. long document limits ==")
        pv_long_pdf = import_file(page, FIX / "long_pages.pdf", confirm=False)
        stats_lp = parse_stats(pv_long_pdf["stats"])
        check("long PDF warning: only first 200 pages parsed", any("205 页" in w and "200 页" in w for w in pv_long_pdf["warn"]), pv_long_pdf["warn"])
        check("long PDF preview meta reflects page limit", "共 205 页" in pv_long_pdf["meta"] and "前 200 页" in pv_long_pdf["meta"], pv_long_pdf["meta"])
        check("long PDF preview caps rendered rows at 200", len(pv_long_pdf["rows"]) == 200, len(pv_long_pdf["rows"]))
        check("long PDF preview reports omitted nodes", "完整结构共 201 个节点" in pv_long_pdf["more"], pv_long_pdf["more"])
        check("long PDF chapter nodes cap at 201", stats_lp is not None and stats_lp[0] == 201, stats_lp)
        click_confirm(page)
        long_pdf_data = page.evaluate("() => MindCanvas.getData()")
        long_pdf_stats = tree_stats(long_pdf_data)
        check("long PDF import stops at 200 pages", long_pdf_stats["nodes"] == 201 and len(long_pdf_data["root"]["children"]) == 200, long_pdf_stats)
        check(
            "long PDF import keeps first 200 pages in order",
            long_pdf_data["root"]["children"][0]["text"] == "第 1 页 长文档测试"
            and long_pdf_data["root"]["children"][-1]["text"] == "第 200 页 长文档测试",
            long_pdf_data["root"]["children"][-1]["text"],
        )
        check(
            "large import applies smart view to collapse notes/branches",
            long_pdf_data["root"]["children"][0].get("noteCollapsed") is True and "这是第 1 页的正文内容" in long_pdf_data["root"]["children"][0].get("note", ""),
            long_pdf_data["root"]["children"][0].get("noteCollapsed"),
        )
        check("long PDF import stays clean/dirty-free", page.evaluate("() => MindCanvas.getState().dirty") is False)

        pv_many = import_file(page, FIX / "many_headings.pdf", confirm=False)
        stats_many = parse_stats(pv_many["stats"])
        check("many-headings PDF warning: node limit reached", any("标题节点数量达到上限 300" in w for w in pv_many["warn"]), pv_many["warn"])
        check("many-headings PDF preview caps nodes at 300", stats_many is not None and stats_many[0] == 300 and "完整结构共 300 个节点" in pv_many["more"], (stats_many, pv_many["more"]))
        check("many-headings PDF preview still renders only 200 rows", len(pv_many["rows"]) == 200, len(pv_many["rows"]))
        click_confirm(page)
        many_data = page.evaluate("() => MindCanvas.getData()")
        many_stats = tree_stats(many_data)
        many_top = many_data["root"]["children"]
        many_root_note = many_data["root"].get("note", "")
        check("many-headings PDF import stops at 300 total nodes", many_stats["nodes"] == 300 and len(many_top) == 299, many_stats)
        check(
            "many-headings PDF keeps same-level sections as siblings",
            many_top[0]["text"] == "第 1 节 标题1" and many_top[-1]["text"] == "第 299 节 标题299",
            (many_top[0]["text"], many_top[-1]["text"]),
        )
        check(
            "many-headings PDF merges capped headings/body into root note as separate paragraphs",
            "第 300 节 标题300" in many_root_note
            and "第 320 节 标题320" in many_root_note
            and "第 300 节 标题300\n\n这是第 300 节的正文说明。" in many_root_note,
            many_root_note[:220],
        )
        check("many-headings PDF first section note intact", many_top[0].get("note") == "这是第 1 节的正文说明。", many_top[0].get("note"))

        pv_long_docx = import_file(page, FIX / "long_document.docx", confirm=False)
        stats_ld = parse_stats(pv_long_docx["stats"])
        check("long DOCX warning: node limit reached", any("节点数量达到上限 300" in w for w in pv_long_docx["warn"]), pv_long_docx["warn"])
        check("long DOCX preview caps nodes at 300 and rows at 200", stats_ld is not None and stats_ld[0] == 300 and len(pv_long_docx["rows"]) == 200 and "完整结构共 300 个节点" in pv_long_docx["more"], (stats_ld, len(pv_long_docx["rows"]), pv_long_docx["more"]))
        click_confirm(page)
        long_docx_data = page.evaluate("() => MindCanvas.getData()")
        long_docx_stats = tree_stats(long_docx_data)
        n_big = find_node(long_docx_data, "大型文档") or {}
        big_children = n_big.get("children", [])
        big_last_child = big_children[-1].get("text") if big_children else None
        check("long DOCX import stops at 300 nodes", long_docx_stats["nodes"] == 300 and len(big_children) == 298, long_docx_stats)
        check(
            "long DOCX merges overflow headings/paragraphs into current heading note",
            bool(n_big.get("note")) and "章节 299" in n_big.get("note", "") and "章节 330" in n_big.get("note", "") and big_last_child == "章节 298",
            (big_last_child, (n_big.get("note") or "")[:80]),
        )
        check("long DOCX note stays bounded", 0 < len(n_big.get("note", "")) <= 16000, len(n_big.get("note", "")))

        pv_notes = import_file(page, FIX / "long_notes.docx", confirm=False)
        stats_notes = parse_stats(pv_notes["stats"])
        check(
            "long-notes DOCX preview warns for per-note 16,000 char cap",
            any("16,000 字符上限" in w for w in pv_notes["warn"]),
            pv_notes["warn"],
        )
        check(
            "long-notes DOCX preview warns for 280,000 char total budget",
            any("280,000 字符预算" in w for w in pv_notes["warn"]),
            pv_notes["warn"],
        )
        check(
            "long-notes DOCX preview stats are bounded",
            stats_notes is not None and stats_notes[0] == 29 and 250000 <= stats_notes[2] <= 280000,
            stats_notes,
        )
        click_confirm(page)
        notes_data = page.evaluate("() => MindCanvas.getData()")
        notes_stats = tree_stats(notes_data)
        n_single = find_node(notes_data, "单节点截断") or {}
        single_note = n_single.get("note", "")
        total_budget_node = find_node(notes_data, "总预算截断") or {}
        budget_nodes = total_budget_node.get("children", [])
        budget_notes = [(c.get("text"), c.get("note") or "") for c in budget_nodes]
        check(
            "long-notes DOCX import enforces per-note 16,000 char limit with truncation marker",
            len(single_note) <= 16000 and single_note.endswith("…[内容已截断]") and single_note.startswith("单节点超长段落开始："),
            (len(single_note), single_note[-20:]),
        )
        check(
            "long-notes DOCX import enforces total 280,000 char note budget",
            notes_stats["chars"] <= 280000 and notes_stats["maxNote"] <= 16000 and notes_stats["nodes"] == 29,
            notes_stats,
        )
        check(
            "long-notes DOCX keeps early budget notes and truncates the exhausted tail",
            len(budget_nodes) == 25
            and "预算段落01结束" in budget_notes[0][1]
            and len(budget_notes[-1][1]) < len(budget_notes[0][1])
            and budget_notes[-1][1].endswith("…[内容已截断]")
            and len(budget_notes[-1][1]) > 0
            and sum(len(x[1]) for x in budget_notes) <= 280000,
            (len(budget_nodes), len(budget_notes[0][1]), len(budget_notes[-1][1]), sum(len(x[1]) for x in budget_notes)),
        )
        check("long-notes DOCX import stays dirty-free", page.evaluate("() => MindCanvas.getState().dirty") is False)

        # ------------------------------------------------------------------
        # 5. Cancellation: preview cancel / Esc / cancel while parsing
        # ------------------------------------------------------------------
        print("== 5. cancellation ==")
        clear_toast(page)
        before_cancel = canon(page.evaluate("() => MindCanvas.getData()"))
        page.locator("#fileInput").set_input_files(str(FIX / "sample_document.pdf"))
        wait_preview(page)
        page.locator("#imCancel").click()
        text = wait_toast(page, "已取消导入，当前知识库未修改", err=False)
        page.wait_for_timeout(200)
        check("cancel button closes preview and shows cancel toast", text == "已取消导入，当前知识库未修改" and page.evaluate("() => document.getElementById('importModal').hidden"), text)
        check("cancel button leaves knowledge base untouched", canon(page.evaluate("() => MindCanvas.getData()")) == before_cancel)

        clear_toast(page)
        page.locator("#fileInput").set_input_files(str(FIX / "sample_document.docx"))
        wait_preview(page)
        page.keyboard.press("Escape")
        text = wait_toast(page, "已取消导入，当前知识库未修改", err=False)
        page.wait_for_timeout(200)
        check("Escape closes preview and cancels import", text == "已取消导入，当前知识库未修改" and page.evaluate("() => document.getElementById('importModal').hidden"), text)
        check("Escape cancel leaves knowledge base untouched", canon(page.evaluate("() => MindCanvas.getData()")) == before_cancel)

        clear_toast(page)
        long_b64 = base64.b64encode((FIX / "long_pages.pdf").read_bytes()).decode("ascii")
        during = page.evaluate(
            """(b64) => {
                const bin = atob(b64);
                const arr = new Uint8Array(bin.length);
                for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
                const file = new File([arr], 'long_pages.pdf', {type: 'application/pdf'});
                const dt = new DataTransfer();
                dt.items.add(file);
                const input = document.getElementById('fileInput');
                input.files = dt.files;
                input.dispatchEvent(new Event('change'));
                const res = {
                    titleDuring: document.getElementById('imTitle').textContent,
                    confirmDisabledDuring: document.getElementById('imConfirm').disabled,
                    modalVisibleDuring: !document.getElementById('importModal').hidden,
                    statsDuring: document.getElementById('imStats').textContent
                };
                document.getElementById('imCancel').click();
                res.modalHiddenAfterClick = document.getElementById('importModal').hidden;
                res.toastAfterClick = document.getElementById('toast').textContent;
                return res;
            }""",
            long_b64,
        )
        page.wait_for_timeout(1200)
        after_loading_cancel = page.evaluate(
            """() => ({
                modalHidden: document.getElementById('importModal').hidden,
                confirmDisabled: document.getElementById('imConfirm').disabled,
                toast: document.getElementById('toast').textContent,
                toastShown: document.getElementById('toast').classList.contains('show')
            })"""
        )
        check(
            "cancel works while parsing is in progress",
            during["titleDuring"] == "正在解析文档…"
            and during["confirmDisabledDuring"] is True
            and during["modalVisibleDuring"] is True
            and during["modalHiddenAfterClick"] is True
            and during["toastAfterClick"] == "已取消导入，当前知识库未修改",
            during,
        )
        check(
            "cancel during parsing never applies a late preview or changes data",
            after_loading_cancel["modalHidden"] is True
            and after_loading_cancel["confirmDisabled"] is True
            and after_loading_cancel["toast"] == "已取消导入，当前知识库未修改"
            and canon(page.evaluate("() => MindCanvas.getData()")) == before_cancel,
            after_loading_cancel,
        )

        # ------------------------------------------------------------------
        # 6. Empty / corrupt / encrypted / scanned / legacy / oversized files
        # ------------------------------------------------------------------
        print("== 6. invalid & edge-case files ==")
        expect_error(page, FIX / "encrypted.pdf", "encrypted PDF", ["导入失败", "加密"])
        expect_error(page, FIX / "scanned_no_text.pdf", "scanned PDF without text", ["导入失败", "扫描版", "OCR"])
        expect_error(page, FIX / "corrupt.pdf", "corrupt PDF", ["导入失败", "损坏"])
        expect_error(page, FIX / "empty.pdf", "empty PDF", ["导入失败", "PDF 文件为空"])
        expect_error(page, FIX / "corrupt.docx", "corrupt DOCX", ["导入失败", "损坏"])
        expect_error(page, FIX / "empty.docx", "empty DOCX", ["导入失败", "DOCX 文件为空"])
        expect_error(page, FIX / "legacy.doc", "legacy .doc", ["暂不支持 .doc", "转换为 .docx"], requires_import_prefix=False)

        huge_path: Path | None = None
        try:
            fd, huge_name = tempfile.mkstemp(prefix="mindcanvas-huge-", suffix=".pdf")
            os.close(fd)
            huge_path = Path(huge_name)
            with open(huge_path, "wb") as fh:
                fh.write(b"%PDF-1.4\n")
                fh.seek(30 * 1024 * 1024 + 16)
                fh.write(b"0")
            check("oversized test file exceeds 30 MB", huge_path.stat().st_size > 30 * 1024 * 1024, huge_path.stat().st_size)
            expect_error(page, huge_path, "oversized >30MB file", ["导入失败", "文件过大", "30 MB"])
        finally:
            if huge_path and huge_path.exists():
                try:
                    huge_path.unlink()
                except OSError:
                    pass

        # ------------------------------------------------------------------
        # 7. Regression: JSON / Markdown / TXT / OPML / XML imports
        # ------------------------------------------------------------------
        print("== 7. existing import formats regression ==")
        clear_toast(page)
        page.evaluate(
            """() => {
                window.__importModalSeen = false;
                const el = document.getElementById('importModal');
                new MutationObserver(() => { if (!el.hidden) window.__importModalSeen = true; })
                    .observe(el, {attributes: true, attributeFilter: ['hidden']});
            }"""
        )

        json_doc = {
            "format": "mindcanvas",
            "version": 1,
            "meta": {"title": "JSON 回归测试", "customMeta": "keep-meta"},
            "layout": "right",
            "root": {
                "id": "root",
                "text": "JSON 根",
                "children": [{"id": "a", "text": "JSON 子节点", "note": "JSON 备注", "customField": "keep-custom"}],
            },
            "relations": [],
        }
        clear_toast(page)
        page.locator("#fileInput").set_input_files(
            {"name": "regression.mindmap.json", "mimeType": "application/json", "buffer": json.dumps(json_doc, ensure_ascii=False).encode("utf-8")}
        )
        page.wait_for_function("() => !document.getElementById('jsonImportModal').hidden", timeout=5000)
        json_choice = page.evaluate(
            """() => ({
                title: document.getElementById('jsonImportTitle').textContent,
                desc: document.getElementById('jsonImportDesc').textContent,
                newChecked: document.getElementById('jsonImportNew').checked,
                replaceChecked: document.getElementById('jsonImportReplace').checked
            })"""
        )
        check(
            "JSON import opens choice modal with new-library selected by default",
            json_choice["newChecked"] and not json_choice["replaceChecked"] and "regression.mindmap.json" in json_choice["desc"],
            json_choice,
        )
        page.locator("#jsonImportOk").click()
        wait_toast(page, "已打开 regression.mindmap.json", err=False)
        page.wait_for_timeout(250)
        check("JSON new-library import closes choice modal", page.evaluate("() => document.getElementById('jsonImportModal').hidden"))
        jd = page.evaluate("() => MindCanvas.getData()")
        j_child = find_node(jd, "JSON 子节点") or {}
        check(
            "JSON import still loads document, meta and custom fields",
            jd["meta"]["title"] == "JSON 回归测试"
            and jd["meta"].get("customMeta") == "keep-meta"
            and jd["layout"] == "right"
            and jd["root"]["text"] == "JSON 根"
            and j_child.get("note") == "JSON 备注"
            and j_child.get("customField") == "keep-custom",
            (jd.get("meta"), jd["root"], j_child),
        )

        opml_text = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>OPML 回归测试</title></head>
  <body>
    <outline text="OPML 根">
      <outline text="OPML 子节点" _note="OPML 备注" url="https://example.com/opml"/>
    </outline>
  </body>
</opml>
"""
        clear_toast(page)
        page.locator("#fileInput").set_input_files({"name": "regression.opml", "mimeType": "application/xml", "buffer": opml_text.encode("utf-8")})
        wait_toast(page, "已打开 regression.opml", err=False)
        page.wait_for_timeout(250)
        od = page.evaluate("() => MindCanvas.getData()")
        o_child = find_node(od, "OPML 子节点") or {}
        check(
            "OPML import still restores title, outline hierarchy, notes and links",
            od["meta"]["title"] == "OPML 回归测试"
            and od["root"]["text"] == "OPML 根"
            and child_titles(od["root"]) == ["OPML 子节点"]
            and o_child.get("note") == "OPML 备注"
            and o_child.get("link") == "https://example.com/opml",
            (od.get("meta"), od["root"], o_child),
        )

        xml_text = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>XML 回归测试</title></head>
  <body>
    <outline text="XML 根">
      <outline text="XML 子项"/>
    </outline>
  </body>
</opml>
"""
        clear_toast(page)
        page.locator("#fileInput").set_input_files({"name": "regression.xml", "mimeType": "application/xml", "buffer": xml_text.encode("utf-8")})
        wait_toast(page, "已打开 regression.xml", err=False)
        page.wait_for_timeout(250)
        xd = page.evaluate("() => MindCanvas.getData()")
        check("XML (OPML-in-XML) import still works", xd["meta"]["title"] == "XML 回归测试" and xd["root"]["text"] == "XML 根" and child_titles(xd["root"]) == ["XML 子项"], xd["root"])

        md_text = "# Markdown 根\n## 章节一\n- 条目 A\n- 条目 B\n## 章节二\n- 条目 C\n"
        clear_toast(page)
        page.locator("#fileInput").set_input_files({"name": "outline.md", "mimeType": "text/markdown", "buffer": md_text.encode("utf-8")})
        wait_toast(page, "已打开 outline.md", err=False)
        page.wait_for_timeout(250)
        md = page.evaluate("() => MindCanvas.getData()")
        md_root = md["root"]
        md_ch1 = find_node(md, "章节一") or {}
        md_ch2 = find_node(md, "章节二") or {}
        check(
            "Markdown outline import still builds heading hierarchy",
            md_root["text"] == "Markdown 根"
            and child_titles(md_root) == ["章节一", "章节二"]
            and child_titles(md_ch1) == ["条目 A", "条目 B"]
            and child_titles(md_ch2) == ["条目 C"],
            (md_root.get("text"), child_titles(md_root), child_titles(md_ch1), child_titles(md_ch2)),
        )

        txt_text = "- TXT 中心\n  - 子项一\n    - 孙项\n  - 子项二\n"
        clear_toast(page)
        page.locator("#fileInput").set_input_files({"name": "outline.txt", "mimeType": "text/plain", "buffer": txt_text.encode("utf-8")})
        wait_toast(page, "已打开 outline.txt", err=False)
        page.wait_for_timeout(250)
        tx = page.evaluate("() => MindCanvas.getData()")
        tx_root = tx["root"]
        tx_c1 = find_node(tx, "子项一") or {}
        check(
            "TXT indented outline import still builds hierarchy",
            tx_root["text"] == "TXT 中心"
            and child_titles(tx_root) == ["子项一", "子项二"]
            and child_titles(tx_c1) == ["孙项"],
            (tx_root.get("text"), child_titles(tx_root), child_titles(tx_c1)),
        )

        check("existing import formats never open the PDF/DOCX preview dialog", page.evaluate("() => !window.__importModalSeen && document.getElementById('importModal').hidden"))
        check("existing import formats keep document clean", page.evaluate("() => MindCanvas.getState().dirty") is False)

        # ------------------------------------------------------------------
        # 8. Mobile 390x844 + dark theme preview layout
        # ------------------------------------------------------------------
        print("== 8. mobile & dark theme preview ==")
        mobile_context = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark", offline=True)
        mpage = mobile_context.new_page()
        m_errors: list[str] = []
        mpage.on("pageerror", lambda e: m_errors.append(str(e)))
        mpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
        mpage.wait_for_timeout(1200)
        m_before = canon(mpage.evaluate("() => MindCanvas.getData()"))
        mpage.locator("#fileInput").set_input_files(str(FIX / "sample_document.pdf"))
        wait_preview(mpage)
        m_info = preview_info(mpage)
        m_geom = mpage.evaluate(
            """() => {
                const rect = el => {
                    const r = el.getBoundingClientRect();
                    return {x: r.x, y: r.y, w: r.width, h: r.height, right: r.right, bottom: r.bottom};
                };
                const card = document.querySelector('#importModal .im-card');
                const modal = document.getElementById('importModal');
                const q = id => rect(document.getElementById(id));
                return {
                    vw: innerWidth, vh: innerHeight,
                    theme: document.documentElement.dataset.theme,
                    card: rect(card), modal: rect(modal),
                    close: q('imClose'), tools: q('imTools'), select: q('imPdfMode'),
                    cancel: q('imCancel'), confirm: q('imConfirm'),
                    cardOverflowX: card.scrollWidth - card.clientWidth,
                    cardBg: getComputedStyle(card).backgroundColor,
                    rowColor: getComputedStyle(document.querySelector('#imBody .im-row-title')).color,
                    title: document.getElementById('imTitle').textContent,
                    rows: document.querySelectorAll('#imBody .im-row').length
                };
            }"""
        )
        check("mobile context loads dark theme", m_geom["theme"] == "dark", m_geom.get("theme"))
        check("mobile preview opens with parsed rows", m_geom["title"].startswith("导入预览：") and m_geom["rows"] == 8 and not m_info["confirmDisabled"], (m_geom["title"], m_geom["rows"]))
        inside = all(
            m_geom[k]["x"] >= -0.5 and m_geom[k]["y"] >= -0.5 and m_geom[k]["right"] <= m_geom["vw"] + 0.5 and m_geom[k]["bottom"] <= m_geom["vh"] + 0.5
            for k in ("card", "close", "tools", "select", "cancel", "confirm")
        )
        check(
            "mobile preview card and all controls fit inside 390x844 viewport",
            inside and m_geom["card"]["w"] <= m_geom["vw"] and m_geom["card"]["h"] <= m_geom["vh"] and m_geom["modal"]["w"] == m_geom["vw"],
            m_geom,
        )
        check("mobile preview card has no horizontal overflow", m_geom["cardOverflowX"] <= 1, m_geom["cardOverflowX"])
        luma_bg = rgb_luma(m_geom["cardBg"])
        luma_text = rgb_luma(m_geom["rowColor"])
        check(
            "dark theme preview uses dark card surface and readable light text",
            luma_bg >= 0 and luma_text >= 0 and luma_bg < 90 and luma_text > 150,
            (m_geom["cardBg"], m_geom["rowColor"]),
        )
        mpage.wait_for_timeout(150)
        mpage.screenshot(path=str(ART / "import-preview-mobile-dark.png"))
        mpage.locator("#imCancel").click()
        wait_toast(mpage, "已取消导入，当前知识库未修改", err=False)
        mpage.wait_for_timeout(200)
        check(
            "mobile cancel closes preview without changing knowledge base",
            mpage.evaluate("() => document.getElementById('importModal').hidden") and canon(mpage.evaluate("() => MindCanvas.getData()")) == m_before,
        )
        mobile_context.close()

        # ------------------------------------------------------------------
        # Final error check
        # ------------------------------------------------------------------
        serious = [e for e in errors if "favicon" not in e.lower()]
        check("desktop run had no page errors", not serious, serious[:3])
        m_serious = [e for e in m_errors if "favicon" not in e.lower()]
        check("mobile run had no page errors", not m_serious, m_serious[:3])

        context.close()
        browser.close()

    passed = sum(1 for _, c, _ in checks if c)
    failed = len(checks) - passed
    print(f"\nIMPORT RESULT: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
