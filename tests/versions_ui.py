#!/usr/bin/env python3
"""Browser acceptance tests for P2/P3 version comparison and restore UI.

Opens the real single-file ``mindcanvas.html`` offline and verifies:

* the version history dialog entry points (desktop File menu and mobile More
  menu), empty state, list selection, read-only comparison rendering, manual
  snapshot creation inside the dialog, keyboard/backdrop dismissal and layer
  ordering;
* ``MindCanvas.versions.diff`` coverage for meta / layout / relations changes,
  node additions, removals, text/note/tag/property/parent modifications,
  ignored view-only fields (collapsed / noteCollapsed), null for missing or
  cross-library snapshots, and strict read-only behavior (document, dirty state,
  undo history and persisted records untouched);
* restoring via confirmation dialog cancel/Esc and confirm, automatic
  before-restore / after-restore snapshots, generated resource labels, library
  persistence, dirty semantics relative to the saved baseline, reload
  persistence, and single-step undo/redo with persisted state;
* ``MindCanvas.versions.restore`` return values, no-change protection, missing
  / cross-library rejection, IndexedDB library write failure rollback and retry,
  and fallback (localStorage) mode restore;
* desktop light theme and mobile 390x844 dark theme (single-column layout,
  viewport fit, no horizontal overflow, readable dark surfaces, XSS-safe text
  rendering).

All flows use offline file:// pages; no external network is used.

Usage:
    python -X utf8 tests/versions_ui.py
    python -X utf8 tests/versions_ui.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/versions_ui.py
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
URL = HTML_PATH.resolve().as_uri()
DEFAULT_TITLE = "可观测性工程实践：指标、日志、链路与 SLO"


def find_browser() -> str | None:
    candidates = [
        os.environ.get("CHROME_PATH"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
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


def find_node(data: dict, node_id: str) -> dict | None:
    for n in walk_nodes(data["root"]):
        if n.get("id") == node_id:
            return n
    return None


def node_text(data: dict, node_id: str) -> str | None:
    n = find_node(data, node_id)
    return None if n is None else n.get("text")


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

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: object = "") -> None:
        checks.append((name, bool(cond), str(detail)))
        print(("  ok    " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))

    def poll(fn, pred, timeout: float = 6.0, interval: float = 0.05):
        end = time.time() + timeout
        val = fn()
        while not pred(val) and time.time() < end:
            time.sleep(interval)
            val = fn()
        return val

    def clear_toast(page) -> None:
        page.evaluate("() => { const t = document.getElementById('toast'); t.className = ''; t.textContent = ''; }")

    def wait_toast(page, substr: str, err: bool | None = False, timeout: int = 12000) -> str:
        page.wait_for_function(
            """([s, e]) => {
                const t = document.getElementById('toast');
                return t.classList.contains('show') && (t.className.includes('err') === e) && t.textContent.includes(s);
            }""",
            arg=[substr, bool(err)],
            timeout=timeout,
        )
        return page.locator("#toast").text_content() or ""

    def wait_boot(page) -> None:
        page.wait_for_timeout(240)

    def snap_flush(page, wait: int = 90) -> None:
        page.evaluate("() => MindCanvas.versions.flush()")
        page.wait_for_timeout(wait)

    def snap_list(page, lib_id: str | None = None) -> list[dict]:
        return page.evaluate(
            "(id) => MindCanvas.versions.list(id == null ? undefined : id)",
            lib_id,
        )

    def snap_get(page, snap_id: str, lib_id: str | None = None) -> dict | None:
        return page.evaluate(
            "([id, lib]) => MindCanvas.versions.get(id, lib == null ? undefined : lib)",
            [snap_id, lib_id],
        )

    def snap_create(page, name: str):
        return page.evaluate("(nm) => MindCanvas.versions.create(nm)", name)

    def raw_idb(page) -> dict:
        return page.evaluate(
            """async () => {
                const db = await new Promise((res, rej) => {
                    const req = indexedDB.open('mindcanvas-libraries');
                    req.onsuccess = () => res(req.result);
                    req.onerror = () => rej(req.error || new Error('open failed'));
                });
                try {
                    const readAll = store => new Promise((res, rej) => {
                        const tx = db.transaction([store], 'readonly');
                        const rq = tx.objectStore(store).getAll();
                        rq.onsuccess = () => res(rq.result || []);
                        rq.onerror = () => rej(rq.error);
                    });
                    const libs = await readAll('libraries');
                    const meta = await readAll('meta');
                    let snapshots = [];
                    let snapshotsError = null;
                    if (db.objectStoreNames.contains('snapshots')) {
                        try { snapshots = await readAll('snapshots'); }
                        catch (e) { snapshotsError = String((e && e.message) || e); }
                    }
                    return {
                        version: db.version,
                        stores: [...db.objectStoreNames],
                        libs,
                        meta,
                        snapshots,
                        snapshotsError,
                        activeId: (meta.find(x => x.key === 'activeId') || {}).value || null
                    };
                } finally { db.close(); }
            }"""
        )

    def libs_by_id(raw: dict) -> dict[str, dict]:
        return {r["id"]: r for r in raw.get("libs", []) if r and r.get("id")}

    def active_record(page, lib_id: str) -> dict:
        return libs_by_id(raw_idb(page)).get(lib_id, {})

    def doc(page) -> dict:
        return page.evaluate("() => MindCanvas.getData()")

    def state(page) -> dict:
        return page.evaluate("() => MindCanvas.getState()")

    def edit_node(page, node_id: str, new_text: str) -> None:
        page.evaluate("(id) => MindCanvas.select(id)", node_id)
        page.wait_for_timeout(120)
        page.keyboard.press("F2")
        page.wait_for_timeout(110)
        if not page.locator("#editor").is_visible():
            raise AssertionError("inline editor did not open for " + node_id)
        page.locator("#editor").fill(new_text)
        page.wait_for_timeout(50)
        page.keyboard.press("Enter")
        page.wait_for_timeout(220)

    def upload_file(page, name: str, text: str) -> None:
        page.locator("#fileInput").set_input_files(
            {"name": name, "mimeType": "application/json", "buffer": text.encode("utf-8")}
        )

    def wait_json_choice(page) -> None:
        page.wait_for_function("() => !document.getElementById('jsonImportModal').hidden", timeout=6000)
        page.wait_for_timeout(80)

    def import_json_new(page, fname: str, payload: dict) -> None:
        clear_toast(page)
        upload_file(page, fname, json.dumps(payload, ensure_ascii=False))
        wait_json_choice(page)
        page.locator("#jsonImportOk").click()
        wait_toast(page, "已保存为新知识库", err=False)
        page.wait_for_timeout(260)

    def switch_to(page, name: str) -> None:
        if page.locator("#libModal").is_hidden():
            page.locator('[data-act="file"]').click()
            page.wait_for_timeout(90)
            page.locator("#menu button", has_text="知识库管理…").click()
            page.wait_for_function("() => !document.getElementById('libModal').hidden", timeout=5000)
            page.wait_for_timeout(150)
        page.wait_for_function(
            "(nm) => [...document.querySelectorAll('#libList .lib-name')].some(e => e.textContent === nm)",
            arg=name,
            timeout=5000,
        )
        clicked = page.evaluate(
            """(nm) => {
                const it = [...document.querySelectorAll('#libList .lib-item')].find(x => (x.querySelector('.lib-name')?.textContent || '') === nm);
                if (!it) return false;
                it.querySelector('.lib-main').click();
                return true;
            }""",
            name,
        )
        if not clicked:
            raise AssertionError("library not found in manager: " + name)
        page.wait_for_function("() => document.getElementById('libModal').hidden", timeout=6000)
        page.wait_for_timeout(280)

    def open_version_history(page) -> None:
        page.locator('[data-act="file"]').click()
        page.wait_for_timeout(90)
        page.locator("#menu button", has_text="版本历史…").click()
        page.wait_for_function("() => !document.getElementById('verModal').hidden", timeout=5000)
        page.wait_for_function(
            """() => {
                const meta = document.getElementById('verMeta');
                const detail = document.getElementById('verDetail');
                return !!meta && meta.textContent.includes('共 ') && !detail.querySelector('.ver-loading');
            }""",
            timeout=6000,
        )
        page.wait_for_timeout(70)

    def ver_items(page) -> list[dict]:
        return page.evaluate(
            """() => [...document.querySelectorAll('#verList .ver-item')].map(el => ({
                id: el.dataset.verId || '',
                name: (el.querySelector('.ver-item-name')?.textContent || ''),
                active: el.classList.contains('active'),
                selected: el.getAttribute('aria-selected')
            }))"""
        )

    def select_version(page, name: str) -> None:
        clicked = page.evaluate(
            """(nm) => {
                const btn = [...document.querySelectorAll('#verList .ver-item')].find(x => (x.querySelector('.ver-item-name')?.textContent || '') === nm);
                if (!btn) return false;
                btn.click();
                return true;
            }""",
            name,
        )
        if not clicked:
            raise AssertionError("version item not found: " + name)
        page.wait_for_function(
            """(nm) => {
                const t = document.querySelector('#verDetail .ver-detail-title');
                const loading = document.querySelector('#verDetail .ver-loading');
                return t && t.textContent === nm && !loading;
            }""",
            arg=name,
            timeout=6000,
        )
        page.wait_for_timeout(60)

    def restore_button(page) -> dict:
        return page.evaluate(
            """() => {
                const b = document.getElementById('verRestore');
                if (!b) return {exists: false};
                return {exists: true, text: b.textContent, disabled: b.disabled};
            }"""
        )

    xss_text = '<img src=x onerror="window.__xss=1"><b>新增节点</b>'
    baseline_doc = {
        "format": "mindcanvas",
        "version": 1,
        "meta": {"title": "版本对比测试", "author": "张三", "keep": "same"},
        "layout": "right",
        "root": {
            "id": "root",
            "text": "根节点",
            "note": "根备注",
            "children": [
                {
                    "id": "keep",
                    "text": "保留节点",
                    "note": "旧备注",
                    "tags": ["旧标签", "共享"],
                    "icon": "⭐",
                    "custom": {"k": "v1", "nested": [1, 2]},
                    "children": [
                        {"id": "child-move", "text": "待移动节点", "children": []},
                        {"id": "child-remove", "text": "将被删除", "children": []},
                    ],
                },
                {"id": "viewonly", "text": "仅视图变化", "note": "不变", "children": []},
                {"id": "parent-b", "text": "目标父节点", "children": []},
            ],
        },
        "relations": [
            {"id": "rel-1", "from": "keep", "to": "parent-b", "label": "旧关联"},
            {"id": "rel-del", "from": "child-move", "to": "root", "label": "删除关联"},
            {"id": "rel-same", "from": "root", "to": "viewonly", "label": "不变关联"},
            {"id": "rel-2", "from": "root", "to": "keep", "label": "端点关联"},
        ],
    }
    current_doc = {
        "format": "mindcanvas",
        "version": 1,
        "meta": {"title": "版本对比测试 v2", "author": "李四", "keep": "same", "extra": "新增字段"},
        "layout": "logic",
        "root": {
            "id": "root",
            "text": "根节点",
            "note": "根备注",
            "children": [
                {
                    "id": "keep",
                    "text": "保留节点（已改）",
                    "note": "新备注",
                    "tags": ["新标签", "共享"],
                    "icon": "🚀",
                    "custom": {"k": "v2", "nested": [1, 2, 3]},
                    "children": [],
                },
                {
                    "id": "viewonly",
                    "text": "仅视图变化",
                    "note": "不变",
                    "collapsed": True,
                    "noteCollapsed": True,
                    "children": [],
                },
                {
                    "id": "parent-b",
                    "text": "目标父节点",
                    "children": [{"id": "child-move", "text": "待移动节点", "children": []}],
                },
                {"id": "added-node", "text": xss_text, "note": "新增备注", "children": []},
            ],
        },
        "relations": [
            {"id": "rel-1", "from": "keep", "to": "parent-b", "label": "新关联"},
            {"id": "rel-same", "from": "root", "to": "viewonly", "label": "不变关联"},
            {"id": "rel-2", "from": "root", "to": "parent-b", "label": "端点关联"},
            {"id": "rel-add", "from": "root", "to": "added-node", "label": "新增关联"},
        ],
    }

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)

            # ==================================================================
            # 1. Version modal, manual creation, diff API coverage & read-only UI
            # ==================================================================
            print("== 1. version history modal, diff coverage, read-only comparison ==")
            ctx1 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page1 = ctx1.new_page()
            errors1: list[str] = []
            page1.on("pageerror", lambda e: errors1.append(str(e)))
            page1.goto(URL, wait_until="load")
            page1.wait_for_timeout(1100)
            wait_boot(page1)

            api_types = page1.evaluate("() => Object.fromEntries(Object.entries(MindCanvas.versions || {}).map(([k, v]) => [k, typeof v]))")
            check(
                "MindCanvas.versions exposes list/get/create/flush/diff/restore while keeping API v2.0",
                page1.evaluate("() => MindCanvas.version") == "2.0"
                and all(api_types.get(k) == "function" for k in ("list", "get", "create", "flush", "diff", "restore")),
                api_types,
            )
            z_layers = page1.evaluate(
                """() => ({
                    theme: document.documentElement.dataset.theme,
                    ver: getComputedStyle(document.getElementById('verModal')).zIndex,
                    modal: getComputedStyle(document.getElementById('modal')).zIndex,
                    verHidden: document.getElementById('verModal').hidden
                })"""
            )
            check(
                "fresh desktop page uses light theme and version overlay sits below confirm modal",
                z_layers["theme"] == "light" and z_layers["ver"] == "79" and z_layers["modal"] == "80" and z_layers["verHidden"],
                z_layers,
            )

            page1.locator('[data-act="file"]').click()
            page1.wait_for_timeout(90)
            file_labels = page1.evaluate("() => [...document.querySelectorAll('#menu button span')].map(e => e.textContent)")
            check(
                "File menu exposes version history and manual snapshot entries",
                "知识库管理…" in file_labels and "版本历史…" in file_labels and "创建版本快照…" in file_labels,
                file_labels,
            )
            page1.locator("#menu button", has_text="版本历史…").click()
            page1.wait_for_function("() => !document.getElementById('verModal').hidden", timeout=5000)
            page1.wait_for_function("() => document.getElementById('verMeta').textContent.includes('共 0 个版本')", timeout=5000)
            page1.wait_for_timeout(80)
            empty_state = page1.evaluate(
                """() => ({
                    title: document.getElementById('verTitle').textContent,
                    meta: document.getElementById('verMeta').textContent,
                    list: document.querySelector('#verList .ver-empty')?.textContent || '',
                    detail: document.querySelector('#verDetail .ver-empty')?.textContent || '',
                    note: document.querySelector('#verModal .ver-foot .ver-note')?.textContent || '',
                    listRole: document.getElementById('verList').getAttribute('role'),
                    modalHidden: document.getElementById('verModal').hidden
                })"""
            )
            check(
                "empty version history dialog shows scope, guidance and readonly footer note",
                not empty_state["modalHidden"] and empty_state["title"] == "版本历史"
                and "共 0 个版本" in empty_state["meta"]
                and "暂无版本快照" in empty_state["list"]
                and "点击下方「创建版本快照」" in empty_state["detail"]
                and "对比只读，不会修改当前文档" in empty_state["note"]
                and empty_state["listRole"] == "listbox",
                empty_state,
            )
            page1.keyboard.press("Escape")
            page1.wait_for_timeout(130)
            check(
                "Escape closes empty version dialog without touching document or snapshots",
                page1.locator("#verModal").is_hidden() and page1.locator("#modal").is_hidden()
                and len(snap_list(page1)) == 0 and state(page1)["dirty"] is False,
            )

            import_json_new(page1, "versions-baseline.json", baseline_doc)
            snap_flush(page1)
            raw1 = raw_idb(page1)
            lib1 = raw1["activeId"]
            check(
                "baseline import creates a new active library with its after-import snapshot",
                doc(page1)["meta"]["title"] == "版本对比测试" and len(raw1["libs"]) == 2
                and len(snap_list(page1)) == 1 and snap_list(page1)[0]["libraryId"] == lib1
                and snap_list(page1)[0]["source"] == "after-import",
                {"libs": len(raw1["libs"]), "snaps": snap_list(page1)},
            )

            open_version_history(page1)
            initial_items = ver_items(page1)
            initial_detail = page1.locator("#verDetail").text_content() or ""
            initial_btn = restore_button(page1)
            check(
                "version dialog lists imported snapshot, renders readonly identical diff and disables restore",
                len(initial_items) == 1 and initial_items[0]["active"] and "共 1 个版本" in (page1.locator("#verMeta").text_content() or "")
                and "只读对比 · 此版本 → 当前文档" in initial_detail
                and "与当前文档完全一致" in initial_detail
                and initial_btn.get("exists") and initial_btn.get("disabled") is True and initial_btn.get("text") == "与当前一致",
                {"items": initial_items, "btn": initial_btn, "detail": initial_detail[:160]},
            )

            # Manual snapshot creation inside the version dialog with validation.
            clear_toast(page1)
            page1.locator("#verCreate").click()
            page1.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page1.wait_for_timeout(70)
            manual_dlg = page1.evaluate(
                """() => ({
                    title: document.getElementById('mTitle').textContent,
                    inputHidden: document.getElementById('mInput').hidden,
                    prefill: document.getElementById('mInput').value,
                    verHidden: document.getElementById('verModal').hidden,
                    verZ: getComputedStyle(document.getElementById('verModal')).zIndex,
                    modalZ: getComputedStyle(document.getElementById('modal')).zIndex
                })"""
            )
            check(
                "creating a version inside the dialog opens prefilled modal above it",
                manual_dlg["title"] == "创建版本快照" and manual_dlg["inputHidden"] is False
                and "手动版本" in manual_dlg["prefill"] and not manual_dlg["verHidden"]
                and manual_dlg["verZ"] == "79" and manual_dlg["modalZ"] == "80",
                manual_dlg,
            )
            page1.locator("#mInput").fill("   ")
            page1.locator("#mOk").click()
            wait_toast(page1, "版本名称不能为空", err=True)
            page1.wait_for_timeout(120)
            check(
                "empty manual version name is rejected while version dialog stays open and list unchanged",
                page1.locator("#modal").is_hidden() and not page1.locator("#verModal").is_hidden()
                and len(ver_items(page1)) == 1,
                ver_items(page1),
            )

            clear_toast(page1)
            page1.locator("#verCreate").click()
            page1.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page1.locator("#mInput").fill("基线快照 v1")
            page1.locator("#mOk").click()
            wait_toast(page1, "已创建版本", err=False)
            page1.wait_for_function(
                """() => {
                    const active = document.querySelector('#verList .ver-item.active .ver-item-name');
                    const title = document.querySelector('#verDetail .ver-detail-title');
                    return active && active.textContent === '基线快照 v1'
                        && title && title.textContent === '基线快照 v1'
                        && !document.querySelector('#verDetail .ver-loading');
                }""",
                timeout=6000,
            )
            snap_flush(page1)
            snaps_v1 = snap_list(page1)
            manual_v1 = next((s for s in snaps_v1 if s["name"] == "基线快照 v1"), {})
            baseline_snap_id = manual_v1.get("id", "")
            item_after_create = ver_items(page1)
            check(
                "manual version created in dialog is persisted, auto-selected and shown as identical",
                len(item_after_create) == 2 and sum(1 for x in item_after_create if x["active"]) == 1
                and next(x for x in item_after_create if x["active"])["name"] == "基线快照 v1"
                and manual_v1.get("kind") == "manual" and manual_v1.get("source") == "manual"
                and manual_v1.get("libraryId") == lib1
                and "与当前文档完全一致" in (page1.locator("#verDetail").text_content() or "")
                and restore_button(page1).get("disabled") is True,
                {"items": item_after_create, "manual": manual_v1 and {k: manual_v1.get(k) for k in ("id", "kind", "source", "libraryId")}},
            )
            page1.locator("#verCloseBtn").click()
            page1.wait_for_timeout(110)
            check("version dialog footer close button dismisses dialog", page1.locator("#verModal").is_hidden())

            # Load richer content changes and exercise the diff API.
            page1.evaluate("(d) => MindCanvas.load(d)", current_doc)
            page1.wait_for_timeout(160)
            snap_flush(page1)
            page1.wait_for_timeout(160)
            raw_before_diff = raw_idb(page1)
            doc_before_diff = doc(page1)
            state_before_diff = state(page1)
            diff1 = page1.evaluate("(id) => MindCanvas.versions.diff(id)", baseline_snap_id)

            diff_identity = (
                diff1 is not None
                and diff1.get("id") == baseline_snap_id
                and diff1.get("libraryId") == lib1
                and diff1.get("name") == "基线快照 v1"
                and diff1.get("kind") == "manual"
                and diff1.get("source") == "manual"
                and diff1.get("createdAt") == manual_v1.get("createdAt")
                and (diff1.get("version") or {}).get("id") == baseline_snap_id
                and (diff1.get("to") or {}).get("title") == "版本对比测试 v2"
            )
            check("diff identifies snapshot metadata, direction and current document summary", diff_identity, diff1 and {k: diff1.get(k) for k in ("id", "libraryId", "name", "kind", "source", "to")})

            summary1 = (diff1 or {}).get("summary") or {}
            layout1 = (diff1 or {}).get("layout") or {}
            check(
                "diff reports meta, layout, node and relation change summary",
                (diff1 or {}).get("changed") is True
                and summary1.get("nodesAdded") == 1 and summary1.get("nodesRemoved") == 1 and summary1.get("nodesModified") == 2
                and summary1.get("added") == 1 and summary1.get("removed") == 1 and summary1.get("modified") == 2
                and summary1.get("meta") == 3 and summary1.get("layout") == 1
                and summary1.get("relationsAdded") == 1 and summary1.get("relationsRemoved") == 1 and summary1.get("relationsModified") == 2
                and layout1.get("changed") is True and layout1.get("before") == "right" and layout1.get("after") == "logic",
                {"summary": summary1, "layout": layout1},
            )
            check(
                "diff exposes identical top-level and nested added/removed/modified node lists",
                canon((diff1 or {}).get("added")) == canon(((diff1 or {}).get("nodes") or {}).get("added"))
                and canon((diff1 or {}).get("removed")) == canon(((diff1 or {}).get("nodes") or {}).get("removed"))
                and canon((diff1 or {}).get("modified")) == canon(((diff1 or {}).get("nodes") or {}).get("modified")),
            )

            added1 = (diff1 or {}).get("added") or []
            removed1 = (diff1 or {}).get("removed") or []
            modified1 = (diff1 or {}).get("modified") or []
            added_node = next((x for x in added1 if x.get("id") == "added-node"), {})
            removed_node = next((x for x in removed1 if x.get("id") == "child-remove"), {})
            keep_mod = next((x for x in modified1 if x.get("id") == "keep"), {})
            move_mod = next((x for x in modified1 if x.get("id") == "child-move"), {})
            check(
                "diff detects added and removed nodes with parent, text, path and depth",
                len(added1) == 1 and added_node.get("text") == xss_text and added_node.get("parentId") == "root"
                and added_node.get("path") == ["根节点", xss_text] and added_node.get("depth") == 1
                and len(removed1) == 1 and removed_node.get("text") == "将被删除" and removed_node.get("parentId") == "keep"
                and removed_node.get("path") == ["根节点", "保留节点", "将被删除"] and removed_node.get("depth") == 2,
                {"added": added1, "removed": removed1},
            )
            keep_changes = {c.get("field"): c for c in (keep_mod.get("changes") or [])}
            check(
                "diff reports node title, note, tags, extra properties while ignoring view-only fields",
                set(keep_changes.keys()) == {"text", "note", "tags", "icon", "custom"}
                and keep_changes["text"].get("before") == "保留节点" and keep_changes["text"].get("after") == "保留节点（已改）"
                and keep_changes["note"].get("before") == "旧备注" and keep_changes["note"].get("after") == "新备注"
                and keep_changes["tags"].get("before") == ["旧标签", "共享"] and keep_changes["tags"].get("after") == ["新标签", "共享"]
                and keep_changes["icon"].get("before") == "⭐" and keep_changes["icon"].get("after") == "🚀"
                and keep_changes["custom"].get("before") == {"k": "v1", "nested": [1, 2]}
                and keep_changes["custom"].get("after") == {"k": "v2", "nested": [1, 2, 3]}
                and "viewonly" not in [x.get("id") for x in modified1]
                and not any(c.get("field") in ("collapsed", "noteCollapsed") for x in modified1 for c in (x.get("changes") or [])),
                {"modified": modified1},
            )
            check(
                "diff detects parent changes with before/after parent text and paths",
                len(modified1) == 2 and move_mod.get("textBefore") == "待移动节点" and move_mod.get("textAfter") == "待移动节点"
                and move_mod.get("parentBefore") == "keep" and move_mod.get("parentAfter") == "parent-b"
                and move_mod.get("parentBeforeText") == "保留节点" and move_mod.get("parentAfterText") == "目标父节点"
                and move_mod.get("pathBefore") == ["根节点", "保留节点", "待移动节点"]
                and move_mod.get("pathAfter") == ["根节点", "目标父节点", "待移动节点"]
                and len(move_mod.get("changes") or []) == 1
                and move_mod["changes"][0].get("field") == "parent"
                and move_mod["changes"][0].get("before") == "keep" and move_mod["changes"][0].get("after") == "parent-b"
                and move_mod["changes"][0].get("beforeText") == "保留节点" and move_mod["changes"][0].get("afterText") == "目标父节点",
                move_mod,
            )

            meta_diff = (diff1 or {}).get("meta") or {}
            meta_fields = {f.get("field"): f for f in (meta_diff.get("fields") or [])}
            check(
                "diff covers meta field changes without including unchanged fields",
                meta_diff.get("changed") is True and set(meta_fields.keys()) == {"title", "author", "extra"}
                and meta_fields["title"].get("before") == "版本对比测试" and meta_fields["title"].get("after") == "版本对比测试 v2"
                and meta_fields["author"].get("before") == "张三" and meta_fields["author"].get("after") == "李四"
                and meta_fields["extra"].get("before") is None and meta_fields["extra"].get("after") == "新增字段"
                and "keep" not in meta_fields,
                meta_diff,
            )

            rel_diff = (diff1 or {}).get("relations") or {}
            rel_added = rel_diff.get("added") or []
            rel_removed = rel_diff.get("removed") or []
            rel_modified = rel_diff.get("modified") or []
            rel_add = next((r for r in rel_added if r.get("id") == "rel-add"), {})
            rel_del = next((r for r in rel_removed if r.get("id") == "rel-del"), {})
            rel1_mod = next((r for r in rel_modified if r.get("id") == "rel-1"), {})
            rel2_mod = next((r for r in rel_modified if r.get("id") == "rel-2"), {})
            rel1_changes = {c.get("field"): c for c in (rel1_mod.get("changes") or [])}
            rel2_changes = {c.get("field"): c for c in (rel2_mod.get("changes") or [])}
            check(
                "diff covers added, removed and modified relations including endpoint texts",
                rel_diff.get("changed") is True
                and len(rel_added) == 1 and rel_add.get("from") == "root" and rel_add.get("to") == "added-node"
                and rel_add.get("label") == "新增关联" and rel_add.get("fromText") == "根节点" and rel_add.get("toText") == xss_text
                and len(rel_removed) == 1 and rel_del.get("from") == "child-move" and rel_del.get("to") == "root"
                and rel_del.get("label") == "删除关联"
                and len(rel_modified) == 2
                and set(rel1_changes.keys()) == {"label"}
                and rel1_changes["label"].get("before") == "旧关联" and rel1_changes["label"].get("after") == "新关联"
                and set(rel2_changes.keys()) == {"to"}
                and rel2_changes["to"].get("before") == "keep" and rel2_changes["to"].get("after") == "parent-b"
                and (rel2_mod.get("before") or {}).get("toText") == "保留节点"
                and rel2_mod.get("toText") == "目标父节点" and rel2_mod.get("fromText") == "根节点",
                rel_diff,
            )
            raw_after_diff = raw_idb(page1)
            check(
                "diff API is strictly read-only for document, dirty state, snapshots and stored libraries",
                canon(doc(page1)) == canon(doc_before_diff) and state(page1)["dirty"] == state_before_diff["dirty"]
                and canon(raw_after_diff) == canon(raw_before_diff),
                {
                    "docSame": canon(doc(page1)) == canon(doc_before_diff),
                    "dirty": [state_before_diff["dirty"], state(page1)["dirty"]],
                    "libsSame": canon(raw_after_diff.get("libs")) == canon(raw_before_diff.get("libs")),
                    "snaps": [len(raw_before_diff.get("snapshots", [])), len(raw_after_diff.get("snapshots", []))],
                },
            )

            manual_v2 = snap_create(page1, "基线快照 v2")
            snap_flush(page1)
            check(
                "manual snapshot of current v2 document is created for no-content-change tests",
                manual_v2 and manual_v2.get("name") == "基线快照 v2" and manual_v2.get("kind") == "manual",
                manual_v2 and {k: manual_v2.get(k) for k in ("id", "name", "kind")},
            )

            view_only_doc = copy.deepcopy(current_doc)
            vnode = find_node(view_only_doc, "viewonly")
            vnode.pop("collapsed", None)
            vnode.pop("noteCollapsed", None)
            anode = find_node(view_only_doc, "added-node")
            anode["collapsed"] = True
            anode["noteCollapsed"] = True
            page1.evaluate("(d) => MindCanvas.load(d)", view_only_doc)
            page1.wait_for_timeout(160)
            snap_flush(page1)
            page1.wait_for_timeout(150)
            diff_view = page1.evaluate("(id) => MindCanvas.versions.diff(id)", manual_v2["id"])
            check(
                "diff ignores collapsed/noteCollapsed so view-only changes are identical",
                diff_view and diff_view.get("changed") is False
                and all(v == 0 for v in ((diff_view.get("summary") or {}).values()))
                and (diff_view.get("nodes") or {}).get("added") == []
                and (diff_view.get("nodes") or {}).get("removed") == []
                and (diff_view.get("nodes") or {}).get("modified") == []
                and (diff_view.get("meta") or {}).get("changed") is False
                and (diff_view.get("layout") or {}).get("changed") is False
                and (diff_view.get("relations") or {}).get("changed") is False,
                diff_view and diff_view.get("summary"),
            )

            # Make a real edit to verify undo history & dirty state are untouched by diff.
            edit_node(page1, "viewonly", "仅视图变化-编辑")
            snap_flush(page1)
            page1.wait_for_timeout(140)
            raw_before_diff3 = raw_idb(page1)
            doc_before_diff3 = doc(page1)
            state_before_diff3 = state(page1)
            diff3 = page1.evaluate("(id) => MindCanvas.versions.diff(id)", manual_v2["id"])
            raw_after_diff3 = raw_idb(page1)
            mod3 = (diff3 or {}).get("modified") or []
            check(
                "diff against edited current document reports only the real content change",
                diff3 and diff3.get("changed") is True and len(mod3) == 1 and mod3[0].get("id") == "viewonly"
                and [c.get("field") for c in mod3[0].get("changes", [])] == ["text"]
                and (diff3.get("summary") or {}).get("nodesModified") == 1
                and (diff3.get("summary") or {}).get("nodesAdded") == 0
                and (diff3.get("summary") or {}).get("nodesRemoved") == 0,
                diff3 and diff3.get("summary"),
            )
            check(
                "diff after editing keeps document, dirty flag and stored library untouched",
                canon(doc(page1)) == canon(doc_before_diff3) and state(page1)["dirty"] is True
                and state_before_diff3["dirty"] is True
                and canon(raw_after_diff3) == canon(raw_before_diff3),
                {"dirty": state(page1)["dirty"], "docSame": canon(doc(page1)) == canon(doc_before_diff3)},
            )
            page1.keyboard.press("Control+z")
            page1.wait_for_timeout(250)
            page1.keyboard.press("Control+y")
            page1.wait_for_timeout(250)
            check(
                "diff leaves undo/redo history intact",
                node_text(doc(page1), "viewonly") == "仅视图变化-编辑" and state(page1)["dirty"] is True,
            )
            page1.keyboard.press("Control+z")
            page1.wait_for_timeout(250)
            check("undo returns to unmodified v2 content", node_text(doc(page1), "viewonly") == "仅视图变化")

            # Open the UI comparison for baseline v1 -> current v2 (only view flags differ in v2).
            doc_before_ui = doc(page1)
            before_ui = poll(
                lambda: raw_idb(page1),
                lambda r: canon(libs_by_id(r).get(lib1, {}).get("doc")) == canon(doc_before_ui),
                timeout=4,
            )
            open_version_history(page1)
            select_version(page1, "基线快照 v1")
            ui_detail = page1.evaluate(
                """() => {
                    const detail = document.getElementById('verDetail');
                    const btn = document.getElementById('verRestore');
                    const chips = [...detail.querySelectorAll('.ver-chip')].map(e => e.textContent);
                    const titles = [...detail.querySelectorAll('.ver-node-title')].map(e => e.textContent);
                    const sections = [...detail.querySelectorAll('.ver-section h4')].map(e => e.firstChild ? e.firstChild.textContent : '');
                    return {
                        text: detail.textContent || '',
                        chips, titles, sections,
                        body: document.querySelector('#verModal .ver-body').textContent || '',
                        imgCount: detail.querySelectorAll('img').length,
                        scriptCount: detail.querySelectorAll('script').length,
                        restore: btn ? {text: btn.textContent, disabled: btn.disabled} : null,
                        xss: window.__xss === undefined ? null : String(window.__xss)
                    };
                }"""
            )
            detail_text = ui_detail["text"]
            check(
                "UI renders readonly comparison header, meta/layout summary chips and restore action",
                "只读对比 · 此版本 → 当前文档" in detail_text
                and "基线快照 v1" in detail_text and "手动版本" in detail_text
                and "+1 节点" in ui_detail["chips"] and "-1 节点" in ui_detail["chips"] and "~2 节点" in ui_detail["chips"]
                and "文档信息 3 项" in ui_detail["chips"]
                and any(c.startswith("布局：向右逻辑图 → 逻辑树") for c in ui_detail["chips"])
                and any(c.startswith("关联线 +1 -1 ~2") for c in ui_detail["chips"])
                and ui_detail["restore"] and ui_detail["restore"]["disabled"] is False
                and ui_detail["restore"]["text"] == "恢复此版本…",
                {"chips": ui_detail["chips"], "restore": ui_detail["restore"]},
            )
            check(
                "UI comparison shows document info, added/removed/modified node and relation sections",
                "文档信息" in ui_detail["sections"] and "新增节点" in ui_detail["sections"]
                and "删除节点" in ui_detail["sections"] and "修改节点" in ui_detail["sections"]
                and "关联线变化" in ui_detail["sections"]
                and "父节点" in detail_text and "保留节点 (keep)" in detail_text and "目标父节点 (parent-b)" in detail_text
                and "新增关联线" in detail_text and "删除关联线" in detail_text and "修改关联线" in detail_text
                and "待移动节点 → 根节点" in detail_text and "· 标签：新增关联" in detail_text
                and "旧关联" in detail_text and "新关联" in detail_text
                and "custom" in detail_text and "v2" in detail_text,
                {"sections": ui_detail["sections"], "titles": ui_detail["titles"]},
            )
            check(
                "comparison renders hostile node/relation text as plain text without scripts, images or execution",
                ui_detail["imgCount"] == 0 and ui_detail["scriptCount"] == 0 and ui_detail["xss"] is None
                and any(xss_text in t or "<img" in t for t in ui_detail["titles"])
                and "<img src=x" in detail_text,
                {"titles": ui_detail["titles"], "xss": ui_detail["xss"], "img": ui_detail["imgCount"], "script": ui_detail["scriptCount"]},
            )
            select_version(page1, "基线快照 v2")
            v2_detail = page1.locator("#verDetail").text_content() or ""
            v2_btn = restore_button(page1)
            check(
                "selecting snapshot with only view-flag differences shows identical state and disables restore",
                "与当前文档完全一致" in v2_detail and v2_btn.get("exists")
                and v2_btn.get("disabled") is True and v2_btn.get("text") == "与当前一致",
                {"btn": v2_btn, "detail": v2_detail[:140]},
            )
            after_ui = raw_idb(page1)
            check(
                "browsing comparisons in dialog does not modify document, dirty state, snapshots or stored libraries",
                canon(doc(page1)) == canon(doc_before_ui) and canon(after_ui.get("snapshots")) == canon(before_ui.get("snapshots"))
                and canon(after_ui.get("libs")) == canon(before_ui.get("libs"))
                and state(page1)["dirty"] is False,
                {
                    "dirty": state(page1)["dirty"],
                    "docTitle": doc(page1)["meta"]["title"],
                    "docSame": canon(doc(page1)) == canon(doc_before_ui),
                    "snapsSame": canon(after_ui.get("snapshots")) == canon(before_ui.get("snapshots")),
                    "libsSame": canon(after_ui.get("libs")) == canon(before_ui.get("libs")),
                },
            )
            page1.keyboard.press("Escape")
            page1.wait_for_timeout(120)
            check("Escape closes populated version dialog", page1.locator("#verModal").is_hidden())
            check("section 1 produced no page errors", len(errors1) == 0, errors1)
            ctx1.close()

            # ==================================================================
            # 2. Library isolation for diff/restore and dialog list scoping
            # ==================================================================
            print("== 2. cross-library isolation for diff/restore ==")
            ctx2 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page2 = ctx2.new_page()
            errors2: list[str] = []
            page2.on("pageerror", lambda e: errors2.append(str(e)))
            page2.goto(URL, wait_until="load")
            page2.wait_for_timeout(1100)
            wait_boot(page2)
            raw2_0 = raw_idb(page2)
            lib_a = raw2_0["activeId"]
            manual_a = snap_create(page2, "A 手动版本")
            snap_flush(page2)
            doc_b = {
                "format": "mindcanvas",
                "version": 1,
                "meta": {"title": "隔离版本库 B"},
                "layout": "right",
                "root": {"id": "b-root", "text": "B 根节点", "children": [{"id": "b-child", "text": "B 子节点"}]},
                "relations": [],
            }
            import_json_new(page2, "versions-isolation-b.json", doc_b)
            snap_flush(page2)
            raw2_1 = raw_idb(page2)
            lib_b = raw2_1["activeId"]
            manual_b = snap_create(page2, "B 手动版本")
            snap_flush(page2)
            snaps_b_before = snap_list(page2)
            raw_before_cross = raw_idb(page2)
            doc_b_before = doc(page2)
            check(
                "cross-library isolation setup has snapshots in both libraries and B active",
                manual_a and manual_b and lib_a != lib_b and manual_a["libraryId"] == lib_a
                and manual_b["libraryId"] == lib_b and len(snaps_b_before) >= 2
                and all(s["libraryId"] == lib_b for s in snaps_b_before)
                and all(s["libraryId"] == lib_a for s in snap_list(page2, lib_a)),
                {"a": manual_a and manual_a["libraryId"], "b": manual_b and manual_b["libraryId"], "active": lib_b},
            )
            cross_results = page2.evaluate(
                """async ([idA, idB, libA, libB]) => {
                    const out = {};
                    out.diffOtherDefault = await MindCanvas.versions.diff(idA);
                    out.diffOtherExplicit = await MindCanvas.versions.diff(idA, libA);
                    out.diffOwnDefault = await MindCanvas.versions.diff(idB);
                    out.diffOwnExplicit = await MindCanvas.versions.diff(idB, libB);
                    out.diffMissing = await MindCanvas.versions.diff('snap-does-not-exist');
                    out.diffEmpty = await MindCanvas.versions.diff('');
                    out.restoreOtherDefault = await MindCanvas.versions.restore(idA);
                    out.restoreOtherExplicit = await MindCanvas.versions.restore(idA, {libraryId: libA});
                    out.restoreMissing = await MindCanvas.versions.restore('snap-does-not-exist');
                    out.restoreEmpty = await MindCanvas.versions.restore('');
                    return out;
                }""",
                [manual_a["id"], manual_b["id"], lib_a, lib_b],
            )
            check(
                "diff rejects snapshots from another library and missing ids while accepting active library",
                cross_results["diffOtherDefault"] is None and cross_results["diffOtherExplicit"] is None
                and cross_results["diffMissing"] is None and cross_results["diffEmpty"] is None
                and isinstance(cross_results["diffOwnDefault"], dict) and cross_results["diffOwnDefault"].get("id") == manual_b["id"]
                and isinstance(cross_results["diffOwnExplicit"], dict) and cross_results["diffOwnExplicit"].get("id") == manual_b["id"],
                {k: (v if v is None or isinstance(v, str) else (v.get("id") if isinstance(v, dict) else "dict")) for k, v in cross_results.items()},
            )
            check(
                "restore rejects missing and cross-library snapshots without changing active library",
                cross_results["restoreOtherDefault"] is None and cross_results["restoreOtherExplicit"] is None
                and cross_results["restoreMissing"] is None and cross_results["restoreEmpty"] is None,
                cross_results["restoreOtherExplicit"],
            )
            snap_flush(page2)
            raw_after_cross = raw_idb(page2)
            check(
                "rejected cross-library/missing access leaves B document, dirty state and snapshots untouched",
                canon(doc(page2)) == canon(doc_b_before) and state(page2)["dirty"] is False
                and canon(raw_after_cross.get("libs")) == canon(raw_before_cross.get("libs"))
                and canon(raw_after_cross.get("snapshots")) == canon(raw_before_cross.get("snapshots"))
                and not any(s.get("source") in ("before-restore", "after-restore") for s in raw_after_cross.get("snapshots", [])),
                {"dirty": state(page2)["dirty"], "docSame": canon(doc(page2)) == canon(doc_b_before)},
            )

            open_version_history(page2)
            names_b = [x["name"] for x in ver_items(page2)]
            check(
                "version dialog in active library lists only its own snapshots",
                "B 手动版本" in names_b and "A 手动版本" not in names_b,
                names_b,
            )
            page2.keyboard.press("Escape")
            page2.wait_for_timeout(100)

            switch_to(page2, DEFAULT_TITLE)
            snap_flush(page2)
            raw_after_switch = raw_idb(page2)
            check(
                "switching back to library A restores its own document and snapshot scope",
                raw_after_switch["activeId"] == lib_a and doc(page2)["meta"]["title"] == DEFAULT_TITLE
                and all(s["libraryId"] == lib_a for s in snap_list(page2))
                and all(x["name"] != "B 手动版本" for x in snap_list(page2)),
                [x["name"] for x in snap_list(page2)],
            )
            cross_after = page2.evaluate(
                """async ([idA, idB]) => ({
                    diffB: await MindCanvas.versions.diff(idB),
                    restoreB: await MindCanvas.versions.restore(idB),
                    diffA: await MindCanvas.versions.diff(idA),
                    restoreMissing: await MindCanvas.versions.restore('snap-missing')
                })""",
                [manual_a["id"], manual_b["id"]],
            )
            check(
                "after switching, previous library snapshot is rejected while active snapshot diff works",
                cross_after["diffB"] is None and cross_after["restoreB"] is None and cross_after["restoreMissing"] is None
                and isinstance(cross_after["diffA"], dict) and cross_after["diffA"].get("changed") is False,
                {k: (v if v is None or isinstance(v, str) else (v.get("changed") if isinstance(v, dict) else "dict")) for k, v in cross_after.items()},
            )
            check("section 2 produced no page errors", len(errors2) == 0, errors2)
            ctx2.close()

            # ==================================================================
            # 3. Restore UI confirmation, snapshots, persistence and undo/redo
            # ==================================================================
            print("== 3. restore confirmation, before/after snapshots, persistence, undo/redo ==")
            ctx3 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page3 = ctx3.new_page()
            errors3: list[str] = []
            page3.on("pageerror", lambda e: errors3.append(str(e)))
            page3.goto(URL, wait_until="load")
            page3.wait_for_timeout(1100)
            wait_boot(page3)
            lib3 = raw_idb(page3)["activeId"]
            orig_s1 = node_text(doc(page3), "s1")
            orig_s2 = node_text(doc(page3), "s2")
            edit_node(page3, "s1", "恢复 A 版本")
            target_a = snap_create(page3, "恢复目标 A")
            snap_flush(page3)
            edit_node(page3, "s2", "恢复 B 版本")
            snap_flush(page3)
            page3.wait_for_timeout(160)
            doc_b_state = doc(page3)
            snaps_pre_restore = snap_list(page3)
            check(
                "restore setup has a manual target and a divergent dirty current state",
                target_a and target_a.get("libraryId") == lib3 and state(page3)["dirty"] is True
                and node_text(doc_b_state, "s1") == "恢复 A 版本" and node_text(doc_b_state, "s2") == "恢复 B 版本",
                {"target": target_a and target_a.get("id"), "s1": node_text(doc_b_state, "s1"), "s2": node_text(doc_b_state, "s2")},
            )

            open_version_history(page3)
            select_version(page3, "恢复目标 A")
            btn3 = restore_button(page3)
            check(
                "changed target version shows enabled restore button in dialog",
                btn3.get("exists") and btn3.get("disabled") is False and btn3.get("text") == "恢复此版本…",
                btn3,
            )

            # Confirmation cancel via Escape.
            clear_toast(page3)
            page3.locator("#verRestore").click()
            page3.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page3.wait_for_timeout(80)
            confirm3 = page3.evaluate(
                """() => ({
                    title: document.getElementById('mTitle').textContent,
                    inputHidden: document.getElementById('mInput').hidden,
                    modalZ: getComputedStyle(document.getElementById('modal')).zIndex,
                    verZ: getComputedStyle(document.getElementById('verModal')).zIndex,
                    verHidden: document.getElementById('verModal').hidden,
                    okText: document.getElementById('mOk').textContent
                })"""
            )
            check(
                "restore opens confirm modal above version dialog with explanatory title and hidden input",
                "恢复版本「恢复目标 A」" in confirm3["title"]
                and "恢复前会自动创建快照" in confirm3["title"]
                and confirm3["inputHidden"] is True and confirm3["modalZ"] == "80" and confirm3["verZ"] == "79"
                and confirm3["verHidden"] is False and confirm3["okText"].strip() == "确定",
                confirm3,
            )
            page3.keyboard.press("Escape")
            page3.wait_for_timeout(140)
            check(
                "Escape cancels restore confirmation only, keeping version dialog and edited document",
                page3.locator("#modal").is_hidden() and not page3.locator("#verModal").is_hidden()
                and canon(doc(page3)) == canon(doc_b_state) and state(page3)["dirty"] is True
                and len(snap_list(page3)) == len(snaps_pre_restore),
                {"verHidden": page3.locator("#verModal").is_hidden(), "snaps": len(snap_list(page3))},
            )

            # Confirmation cancel via button.
            clear_toast(page3)
            page3.locator("#verRestore").click()
            page3.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page3.locator("#mCancel").click()
            page3.wait_for_timeout(140)
            check(
                "Cancel button aborts restore without modifying document or creating snapshots",
                page3.locator("#modal").is_hidden() and not page3.locator("#verModal").is_hidden()
                and canon(doc(page3)) == canon(doc_b_state) and state(page3)["dirty"] is True
                and len(snap_list(page3)) == len(snaps_pre_restore),
                {"snaps": len(snap_list(page3))},
            )

            # Confirm restore.
            clear_toast(page3)
            page3.locator("#verRestore").click()
            page3.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page3.locator("#mOk").click()
            t_restore = wait_toast(page3, "已恢复版本：恢复目标 A（可撤销）", err=False, timeout=12000)
            page3.wait_for_function("() => document.getElementById('verModal').hidden", timeout=6000)
            page3.wait_for_timeout(220)
            snap_flush(page3)
            page3.wait_for_timeout(140)
            restored_doc = doc(page3)
            raw3 = raw_idb(page3)
            rec3 = libs_by_id(raw3).get(lib3, {})
            check(
                "confirmed restore replaces current document, closes dialog and shows undoable toast",
                node_text(restored_doc, "s1") == "恢复 A 版本" and node_text(restored_doc, "s2") == orig_s2
                and state(page3)["dirty"] is True and "恢复目标 A" in t_restore
                and page3.locator("#verModal").is_hidden() and page3.locator("#modal").is_hidden(),
                {"toast": t_restore, "s1": node_text(restored_doc, "s1"), "s2": node_text(restored_doc, "s2"), "dirty": state(page3)["dirty"]},
            )
            check(
                "restored document is persisted to active library record with dirty state",
                canon(rec3.get("doc")) == canon(restored_doc) and rec3.get("dirty") is True
                and rec3.get("savedCore") == libs_by_id(raw3)[lib3].get("savedCore"),
                {"persistedDirty": rec3.get("dirty"), "docSame": canon(rec3.get("doc")) == canon(restored_doc)},
            )
            target_full = snap_get(page3, target_a["id"])
            target_doc = (target_full or {}).get("doc")
            check(
                "restored document matches target snapshot content",
                target_doc is not None and canon(restored_doc) == canon(target_doc),
                {"targetTitle": target_doc and target_doc["meta"]["title"]},
            )

            snaps3 = snap_list(page3)
            before_summary = next((s for s in snaps3 if s["source"] == "before-restore"), None)
            after_summary = next((s for s in snaps3 if s["source"] == "after-restore"), None)
            before_full = snap_get(page3, before_summary["id"]) if before_summary else None
            after_full = snap_get(page3, after_summary["id"]) if after_summary else None
            check(
                "restore creates before-restore and after-restore automatic snapshots with expected content",
                before_summary is not None and after_summary is not None
                and before_summary.get("kind") == "auto" and after_summary.get("kind") == "auto"
                and "恢复前" in before_summary.get("name", "") and "恢复后" in after_summary.get("name", "")
                and before_full is not None and canon(before_full.get("doc")) == canon(doc_b_state)
                and after_full is not None and canon(after_full.get("doc")) == canon(restored_doc)
                and all(s.get("libraryId") == lib3 for s in (before_summary, after_summary)),
                {"before": before_summary and before_summary.get("name"), "after": after_summary and after_summary.get("name")},
            )

            # Single-step undo/redo after restore, persisted to library.
            page3.keyboard.press("Control+z")
            page3.wait_for_timeout(280)
            snap_flush(page3)
            page3.wait_for_timeout(170)
            undo_doc = doc(page3)
            undo_rec = poll(
                lambda: libs_by_id(raw_idb(page3)).get(lib3, {}),
                lambda r: canon(r.get("doc")) == canon(doc_b_state),
                timeout=4,
            )
            check(
                "undo after restore returns to previous dirty state in one step and persists it",
                canon(undo_doc) == canon(doc_b_state) and state(page3)["dirty"] is True
                and canon(undo_rec.get("doc")) == canon(doc_b_state) and undo_rec.get("dirty") is True,
                {"s1": node_text(undo_doc, "s1"), "s2": node_text(undo_doc, "s2"), "dirty": state(page3)["dirty"], "persisted": undo_rec.get("dirty")},
            )
            page3.keyboard.press("Control+y")
            page3.wait_for_timeout(280)
            snap_flush(page3)
            page3.wait_for_timeout(170)
            redo_doc = doc(page3)
            redo_rec = poll(
                lambda: libs_by_id(raw_idb(page3)).get(lib3, {}),
                lambda r: canon(r.get("doc")) == canon(restored_doc),
                timeout=4,
            )
            check(
                "redo after restore reapplies restored version and persists it",
                canon(redo_doc) == canon(restored_doc) and state(page3)["dirty"] is True
                and canon(redo_rec.get("doc")) == canon(restored_doc) and redo_rec.get("dirty") is True,
                {"s1": node_text(redo_doc, "s1"), "s2": node_text(redo_doc, "s2"), "dirty": state(page3)["dirty"]},
            )

            # Reload persistence.
            page3.reload(wait_until="load")
            page3.wait_for_timeout(1150)
            wait_boot(page3)
            snap_flush(page3)
            reloaded_doc = doc(page3)
            reloaded_snaps = snap_list(page3)
            check(
                "reload preserves restored document, dirty flag and before/after restore snapshots",
                canon(reloaded_doc) == canon(restored_doc) and state(page3)["dirty"] is True
                and any(s["id"] == before_summary["id"] for s in reloaded_snaps)
                and any(s["id"] == after_summary["id"] for s in reloaded_snaps),
                {"dirty": state(page3)["dirty"], "sources": [s["source"] for s in reloaded_snaps][:6]},
            )
            check("section 3 produced no page errors", len(errors3) == 0, errors3)
            ctx3.close()

            # ==================================================================
            # 4. API restore return value, saved dirty semantics, no-op & toast
            # ==================================================================
            print("== 4. API restore result, dirty baseline semantics, no-op protection ==")
            ctx4 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page4 = ctx4.new_page()
            errors4: list[str] = []
            page4.on("pageerror", lambda e: errors4.append(str(e)))
            page4.goto(URL, wait_until="load")
            page4.wait_for_timeout(1100)
            wait_boot(page4)
            lib4 = raw_idb(page4)["activeId"]
            orig_doc4 = doc(page4)
            orig_s1_4 = node_text(orig_doc4, "s1")
            edit_node(page4, "s1", "API 恢复编辑")
            snap_flush(page4)
            snaps4 = snap_list(page4)
            before_edit = next((s for s in snaps4 if s["source"] == "before-edit"), None)
            check(
                "restore API setup has a before-edit snapshot of the saved initial document",
                before_edit is not None and canon((snap_get(page4, before_edit["id"]) or {}).get("doc")) == canon(orig_doc4)
                and state(page4)["dirty"] is True,
                before_edit and before_edit.get("name"),
            )
            res4 = page4.evaluate("(id) => MindCanvas.versions.restore(id)", before_edit["id"]) if before_edit else None
            page4.wait_for_timeout(180)
            snap_flush(page4)
            page4.wait_for_timeout(160)
            doc4_after = doc(page4)
            raw4_after = raw_idb(page4)
            rec4_after = libs_by_id(raw4_after).get(lib4, {})
            check(
                "restore API returns structured success with before/after snapshot ids and undoable flags",
                isinstance(res4, dict) and res4.get("ok") is True and res4.get("changed") is True
                and res4.get("id") == before_edit["id"] and res4.get("libraryId") == lib4
                and res4.get("name") == before_edit["name"] and res4.get("source") == "before-edit"
                and isinstance(res4.get("beforeSnapshotId"), str) and isinstance(res4.get("afterSnapshotId"), str)
                and res4.get("dirty") is False and res4.get("undoable") is True,
                res4,
            )
            check(
                "restoring saved baseline clears dirty state and persists clean document",
                canon(doc4_after) == canon(orig_doc4) and state(page4)["dirty"] is False
                and canon(rec4_after.get("doc")) == canon(orig_doc4) and rec4_after.get("dirty") is False,
                {"dirty": state(page4)["dirty"], "recDirty": rec4_after.get("dirty")},
            )
            snaps4_after = snap_list(page4)
            br4 = next((s for s in snaps4_after if s["source"] == "before-restore"), None)
            ar4 = next((s for s in snaps4_after if s["source"] == "after-restore"), None)
            check(
                "API restore created before-restore snapshot of edited state and after-restore snapshot of baseline",
                br4 and ar4 and br4["id"] == res4.get("beforeSnapshotId") and ar4["id"] == res4.get("afterSnapshotId")
                and canon((snap_get(page4, br4["id"]) or {}).get("doc")) != canon(orig_doc4)
                and node_text((snap_get(page4, br4["id"]) or {}).get("doc", {"root": {}}), "s1") == "API 恢复编辑"
                and canon((snap_get(page4, ar4["id"]) or {}).get("doc")) == canon(orig_doc4),
                {"before": br4 and br4["id"], "after": ar4 and ar4["id"]},
            )

            page4.keyboard.press("Control+z")
            page4.wait_for_timeout(260)
            page4.wait_for_timeout(150)
            check(
                "undo of API restore returns to edited dirty state",
                node_text(doc(page4), "s1") == "API 恢复编辑" and state(page4)["dirty"] is True
                and active_record(page4, lib4).get("dirty") is True,
            )
            page4.keyboard.press("Control+y")
            page4.wait_for_timeout(260)
            page4.wait_for_timeout(150)
            check(
                "redo of API restore returns to saved clean state",
                canon(doc(page4)) == canon(orig_doc4) and state(page4)["dirty"] is False
                and active_record(page4, lib4).get("dirty") is False,
            )

            raw_before_noop = raw_idb(page4)
            res_noop = page4.evaluate("(id) => MindCanvas.versions.restore(id)", before_edit["id"]) if before_edit else None
            page4.wait_for_timeout(180)
            snap_flush(page4)
            page4.wait_for_timeout(140)
            raw_after_noop = raw_idb(page4)
            check(
                "restore API on unchanged content is a no-op returning changed=false without writes",
                isinstance(res_noop, dict) and res_noop.get("ok") is True and res_noop.get("changed") is False
                and res_noop.get("id") == before_edit["id"] and res_noop.get("libraryId") == lib4
                and res_noop.get("name") == before_edit["name"] and res_noop.get("source") == "before-edit"
                and canon(doc(page4)) == canon(orig_doc4) and state(page4)["dirty"] is False
                and canon(raw_after_noop) == canon(raw_before_noop),
                {
                    "result": res_noop,
                    "snapsBefore": len(raw_before_noop.get("snapshots", [])),
                    "snapsAfter": len(raw_after_noop.get("snapshots", [])),
                    "snapsSame": canon(raw_after_noop.get("snapshots")) == canon(raw_before_noop.get("snapshots")),
                    "libsSame": canon(raw_after_noop.get("libs")) == canon(raw_before_noop.get("libs")),
                    "libsBefore": [{k: r.get(k) for k in ("id", "updatedAt", "dirty")} for r in raw_before_noop.get("libs", [])],
                    "libsAfter": [{k: r.get(k) for k in ("id", "updatedAt", "dirty")} for r in raw_after_noop.get("libs", [])],
                    "docSame": canon(doc(page4)) == canon(orig_doc4),
                    "dirty": state(page4)["dirty"],
                },
            )

            # UI no-change toast branch (state changes between detail rendering and confirm).
            open_version_history(page4)
            # before-restore holds the edited state and differs from current saved baseline.
            select_version(page4, br4["name"])
            page4.wait_for_function("() => { const b = document.getElementById('verRestore'); return b && !b.disabled && b.textContent === '恢复此版本…'; }", timeout=5000)
            clear_toast(page4)
            page4.locator("#verRestore").click()
            page4.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            # Simulate concurrent change making current doc identical to target before confirm.
            edited_full = snap_get(page4, br4["id"])
            page4.evaluate("(d) => MindCanvas.load(d)", edited_full["doc"])
            page4.wait_for_timeout(180)
            page4.locator("#mOk").click()
            t_noop = wait_toast(page4, "当前文档与该版本一致，无需恢复", err=False, timeout=10000)
            page4.wait_for_timeout(300)
            check(
                "UI restore shows no-change toast when document becomes identical before confirmation",
                "当前文档与该版本一致，无需恢复" in t_noop
                and page4.locator("#modal").is_hidden() and not page4.locator("#verModal").is_hidden()
                and canon(doc(page4)) == canon(edited_full["doc"])
                and not any(s.get("source") in ("before-restore", "after-restore") and s.get("createdAt", 0) > max(x.get("createdAt", 0) for x in snaps4_after) for s in snap_list(page4)),
                {"toast": t_noop, "verHidden": page4.locator("#verModal").is_hidden()},
            )
            page4.keyboard.press("Escape")
            page4.wait_for_timeout(110)
            check("no-change flow closes version dialog cleanly", page4.locator("#verModal").is_hidden())
            check("section 4 produced no page errors", len(errors4) == 0, errors4)
            ctx4.close()

            # ==================================================================
            # 5. Library write failure rollback and successful retry
            # ==================================================================
            print("== 5. library write failure protection and retry ==")
            ctx5 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page5 = ctx5.new_page()
            errors5: list[str] = []
            page5.on("pageerror", lambda e: errors5.append(str(e)))
            page5.goto(URL, wait_until="load")
            page5.wait_for_timeout(1100)
            wait_boot(page5)
            lib5 = raw_idb(page5)["activeId"]
            baseline_doc5 = doc(page5)
            baseline_snap = snap_create(page5, "失败保护基线")
            snap_flush(page5)
            edit_node(page5, "s1", "失败保护修改后")
            snap_flush(page5)
            page5.wait_for_timeout(150)
            modified_doc5 = doc(page5)
            snaps5_before = snap_list(page5)
            check(
                "failure test setup has baseline snapshot and differing dirty document",
                baseline_snap and baseline_snap["libraryId"] == lib5 and state(page5)["dirty"] is True
                and canon(modified_doc5) != canon(baseline_doc5)
                and node_text(modified_doc5, "s1") == "失败保护修改后",
                {"dirty": state(page5)["dirty"], "snaps": len(snaps5_before)},
            )
            open_version_history(page5)
            select_version(page5, "失败保护基线")
            page5.wait_for_function("() => { const b = document.getElementById('verRestore'); return b && !b.disabled && b.textContent === '恢复此版本…'; }", timeout=5000)
            snap_flush(page5)
            page5.wait_for_timeout(160)
            raw5_before = raw_idb(page5)
            patched = page5.evaluate(
                """() => {
                    try {
                        if (!window.__origTx) {
                            window.__origTx = IDBDatabase.prototype.transaction;
                            IDBDatabase.prototype.transaction = function(stores, mode, ...rest) {
                                const names = Array.isArray(stores) ? stores : [stores];
                                if (window.__failLibWrite && mode === 'readwrite' && names.includes('libraries')) {
                                    throw new Error('simulated library write failure');
                                }
                                return window.__origTx.call(this, stores, mode, ...rest);
                            };
                        }
                        window.__failLibWrite = true;
                        return true;
                    } catch (e) { window.__patchError = String(e); return false; }
                }"""
            )
            clear_toast(page5)
            page5.locator("#verRestore").click()
            page5.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page5.locator("#mOk").click()
            t_fail = wait_toast(page5, "恢复失败，当前知识库未修改", err=True, timeout=10000)
            page5.wait_for_timeout(320)
            snap_flush(page5)
            page5.wait_for_timeout(140)
            raw5_fail = raw_idb(page5)
            snaps5_fail = snap_list(page5)
            fail_ui = page5.evaluate(
                """() => ({
                    modalHidden: document.getElementById('modal').hidden,
                    verHidden: document.getElementById('verModal').hidden,
                    verBusy: document.getElementById('verModal').classList.contains('ver-busy')
                })"""
            )
            check(
                "library write failure during restore shows error toast and keeps dialog usable",
                patched and "恢复失败，当前知识库未修改" in t_fail
                and fail_ui["modalHidden"] and not fail_ui["verHidden"] and not fail_ui["verBusy"],
                {"patched": patched, "toast": t_fail, "ui": fail_ui, "patchError": page5.evaluate("() => window.__patchError || ''")},
            )
            check(
                "failed restore leaves document, dirty state, history and library record fully unchanged",
                canon(doc(page5)) == canon(modified_doc5) and state(page5)["dirty"] is True
                and canon(libs_by_id(raw5_fail)[lib5]["doc"]) == canon(modified_doc5)
                and libs_by_id(raw5_fail)[lib5]["dirty"] is True
                and canon(raw5_fail.get("snapshots")) == canon(raw5_before.get("snapshots"))
                and not any(s.get("source") in ("before-restore", "after-restore") for s in snaps5_fail)
                and canon([s["id"] for s in snaps5_fail]) == canon([s["id"] for s in snaps5_before]),
                {
                    "docSame": canon(doc(page5)) == canon(modified_doc5),
                    "dirty": state(page5)["dirty"],
                    "sources": [s["source"] for s in snaps5_fail],
                    "snapSame": canon(raw5_fail.get("snapshots")) == canon(raw5_before.get("snapshots")),
                },
            )

            page5.evaluate("() => { window.__failLibWrite = false; }")
            page5.keyboard.press("Escape")
            page5.wait_for_timeout(120)
            page5.keyboard.press("Control+z")
            page5.wait_for_timeout(260)
            page5.wait_for_timeout(150)
            undo_fail = doc(page5)
            undo_dirty = state(page5)["dirty"]
            page5.keyboard.press("Control+y")
            page5.wait_for_timeout(260)
            page5.wait_for_timeout(150)
            redo_fail = doc(page5)
            redo_dirty = state(page5)["dirty"]
            check(
                "undo/redo history still works after failed restore",
                canon(undo_fail) == canon(baseline_doc5) and undo_dirty is False
                and canon(redo_fail) == canon(modified_doc5) and redo_dirty is True,
                {
                    "undoS1": node_text(undo_fail, "s1"),
                    "redoS1": node_text(redo_fail, "s1"),
                    "undoSame": canon(undo_fail) == canon(baseline_doc5),
                    "redoSame": canon(redo_fail) == canon(modified_doc5),
                    "undoDirty": undo_dirty,
                    "redoDirty": redo_dirty,
                },
            )

            open_version_history(page5)
            select_version(page5, "失败保护基线")
            page5.wait_for_function("() => { const b = document.getElementById('verRestore'); return b && !b.disabled && b.textContent === '恢复此版本…'; }", timeout=5000)
            clear_toast(page5)
            page5.locator("#verRestore").click()
            page5.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page5.locator("#mOk").click()
            t_retry = wait_toast(page5, "已恢复版本：失败保护基线（可撤销）", err=False, timeout=12000)
            page5.wait_for_function("() => document.getElementById('verModal').hidden", timeout=6000)
            page5.wait_for_timeout(220)
            snap_flush(page5)
            page5.wait_for_timeout(160)
            retry_doc = doc(page5)
            retry_snaps = snap_list(page5)
            retry_before = next((s for s in retry_snaps if s["source"] == "before-restore"), None)
            retry_after = next((s for s in retry_snaps if s["source"] == "after-restore"), None)
            check(
                "retry after failure succeeds, restores baseline cleanly and creates before/after snapshots",
                "已恢复版本：失败保护基线（可撤销）" in t_retry
                and canon(retry_doc) == canon(baseline_doc5) and state(page5)["dirty"] is False
                and canon(active_record(page5, lib5).get("doc")) == canon(baseline_doc5)
                and active_record(page5, lib5).get("dirty") is False
                and retry_before is not None and retry_after is not None
                and canon((snap_get(page5, retry_before["id"]) or {}).get("doc")) == canon(modified_doc5)
                and canon((snap_get(page5, retry_after["id"]) or {}).get("doc")) == canon(baseline_doc5),
                {"toast": t_retry, "docSame": canon(retry_doc) == canon(baseline_doc5), "before": retry_before and retry_before["id"], "after": retry_after and retry_after["id"]},
            )
            page5.keyboard.press("Control+z")
            page5.wait_for_timeout(260)
            page5.wait_for_timeout(150)
            check(
                "undo after retried restore returns to modified dirty state",
                canon(doc(page5)) == canon(modified_doc5) and state(page5)["dirty"] is True,
            )
            page5.keyboard.press("Control+y")
            page5.wait_for_timeout(260)
            page5.wait_for_timeout(150)
            check(
                "redo after retried restore returns to clean baseline",
                canon(doc(page5)) == canon(baseline_doc5) and state(page5)["dirty"] is False,
            )
            check("section 5 produced no page errors", len(errors5) == 0, errors5)
            ctx5.close()

            # ==================================================================
            # 6. Fallback (localStorage) restore works and persists undo/redo
            # ==================================================================
            print("== 6. localStorage fallback restore ==")
            ctx6 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            ctx6.add_init_script(script="(() => { try { Object.defineProperty(window, 'indexedDB', {value: undefined, configurable: true}); } catch {} })();")
            page6 = ctx6.new_page()
            errors6: list[str] = []
            page6.on("pageerror", lambda e: errors6.append(str(e)))
            page6.goto(URL, wait_until="load")
            page6.wait_for_timeout(1100)
            wait_boot(page6)
            fb6 = page6.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1') || 'null')")
            fb_lib6 = fb6["libs"][0] if fb6 and fb6.get("libs") else {}
            orig_doc6 = doc(page6)
            edit_node(page6, "s1", "回退恢复编辑")
            snap_flush(page6)
            page6.wait_for_timeout(140)
            snaps6 = snap_list(page6)
            before_edit6 = next((s for s in snaps6 if s["source"] == "before-edit"), None)
            check(
                "fallback mode stores before-edit snapshot in localStorage key",
                fb_lib6 and fb_lib6.get("id") and before_edit6 is not None
                and page6.evaluate("() => !!localStorage.getItem('mindcanvas.snapshots.fallback.v1')")
                and state(page6)["dirty"] is True,
                before_edit6 and before_edit6.get("id"),
            )
            res6 = page6.evaluate("(id) => MindCanvas.versions.restore(id)", before_edit6["id"]) if before_edit6 else None
            page6.wait_for_timeout(200)
            snap_flush(page6)
            page6.wait_for_timeout(160)
            fb6_after = page6.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1') || 'null')")
            fb_rec6 = fb6_after["libs"][0] if fb6_after and fb6_after.get("libs") else {}
            fb_snaps6 = page6.evaluate(
                """() => {
                    const raw = JSON.parse(localStorage.getItem('mindcanvas.snapshots.fallback.v1') || 'null');
                    return raw && Array.isArray(raw.snapshots) ? raw.snapshots : [];
                }"""
            )
            check(
                "fallback restore returns success, updates fallback library and creates before/after snapshots",
                isinstance(res6, dict) and res6.get("ok") is True and res6.get("changed") is True
                and canon(doc(page6)) == canon(orig_doc6) and state(page6)["dirty"] is False
                and canon(fb_rec6.get("doc")) == canon(orig_doc6) and fb_rec6.get("dirty") is False
                and any(s.get("source") == "before-restore" and s.get("libraryId") == fb_lib6.get("id") for s in fb_snaps6)
                and any(s.get("source") == "after-restore" and s.get("libraryId") == fb_lib6.get("id") for s in fb_snaps6),
                {"result": res6 and {k: res6.get(k) for k in ("ok", "changed", "dirty", "undoable")}, "sources": [s.get("source") for s in fb_snaps6]},
            )
            page6.keyboard.press("Control+z")
            page6.wait_for_timeout(260)
            page6.wait_for_timeout(150)
            check(
                "fallback undo restores edited state and persists to fallback library",
                node_text(doc(page6), "s1") == "回退恢复编辑" and state(page6)["dirty"] is True
                and node_text(page6.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1')).libs[0].doc"), "s1") == "回退恢复编辑",
            )
            page6.keyboard.press("Control+y")
            page6.wait_for_timeout(260)
            page6.wait_for_timeout(150)
            check(
                "fallback redo restores saved baseline and persists clean fallback library",
                canon(doc(page6)) == canon(orig_doc6) and state(page6)["dirty"] is False
                and page6.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1')).libs[0].dirty") is False,
            )
            check("section 6 produced no page errors", len(errors6) == 0, errors6)
            ctx6.close()

            # ==================================================================
            # 7. Mobile dark theme version dialog layout, menu entries, overflow
            # ==================================================================
            print("== 7. mobile dark theme dialog layout and menu entries ==")
            ctx7 = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark", offline=True)
            page7 = ctx7.new_page()
            errors7: list[str] = []
            page7.on("pageerror", lambda e: errors7.append(str(e)))
            page7.goto(URL, wait_until="load")
            page7.wait_for_timeout(1150)
            wait_boot(page7)
            check("mobile dark context loads dark theme", page7.evaluate("() => document.documentElement.dataset.theme") == "dark")

            page7.locator('[data-act="more"]').click()
            page7.wait_for_timeout(140)
            more_labels = page7.evaluate("() => [...document.querySelectorAll('#menu button span')].map(e => e.textContent)")
            check(
                "mobile More menu exposes version history and manual snapshot entries",
                "版本历史…" in more_labels and "创建版本快照…" in more_labels and "知识库管理…" in more_labels,
                more_labels,
            )
            page7.locator("#menu button", has_text="创建版本快照…").click()
            page7.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page7.wait_for_timeout(70)
            clear_toast(page7)
            page7.locator("#mInput").fill("移动端基线")
            page7.locator("#mOk").click()
            wait_toast(page7, "已创建版本：移动端基线", err=False, timeout=10000)
            page7.wait_for_timeout(200)
            check(
                "mobile manual snapshot creation succeeds and closes modal",
                page7.locator("#modal").is_hidden() and len(snap_list(page7)) == 1
                and snap_list(page7)[0]["name"] == "移动端基线",
                snap_list(page7),
            )

            page7.evaluate(
                """() => {
                    const d = MindCanvas.getData();
                    const longText = '移动端极长的修改节点标题用于检查自动换行和横向溢出保护_' +
                        'EnglishLongTokenWithoutAnySpaces'.repeat(3);
                    d.root.children[0].text = longText;
                    d.root.children[0].note = '移动端备注说明：' + '很长的备注内容'.repeat(8);
                    d.root.children.push({
                        id: 'mobile-added',
                        text: '移动端新增节点 <img src=x onerror="window.__xss=1"> ' + '新增长文本'.repeat(6),
                        note: '新增备注'
                    });
                    d.layout = 'logic';
                    d.meta.title = '移动端版本对比测试';
                    MindCanvas.load(d);
                }"""
            )
            page7.wait_for_timeout(220)
            page7.locator('[data-act="more"]').click()
            page7.wait_for_timeout(120)
            page7.locator("#menu button", has_text="版本历史…").click()
            page7.wait_for_function("() => !document.getElementById('verModal').hidden", timeout=5000)
            page7.wait_for_function(
                """() => {
                    const t = document.querySelector('#verDetail .ver-detail-title');
                    const loading = document.querySelector('#verDetail .ver-loading');
                    const btn = document.getElementById('verRestore');
                    return t && t.textContent === '移动端基线' && !loading && btn && !btn.disabled;
                }""",
                timeout=6000,
            )
            page7.wait_for_timeout(120)
            m7 = page7.evaluate(
                """() => {
                    const r = el => { const b = el.getBoundingClientRect(); return {x:b.x,y:b.y,w:b.width,h:b.height,right:b.right,bottom:b.bottom}; };
                    const card = document.querySelector('#verModal .ver-card');
                    const listPane = document.querySelector('#verModal .ver-list-pane');
                    const list = document.getElementById('verList');
                    const detail = document.getElementById('verDetail');
                    const restore = document.getElementById('verRestore');
                    const body = document.querySelector('#verModal .ver-body');
                    const foot = document.querySelector('#verModal .ver-foot');
                    const note = document.querySelector('#verModal .ver-foot .ver-note');
                    const detailText = detail.textContent || '';
                    return {
                        vw: innerWidth, vh: innerHeight,
                        card: r(card), listPane: r(listPane), list: r(list), detail: r(detail),
                        restore: r(restore), body: r(body), foot: r(foot),
                        cardOverflowX: card.scrollWidth - card.clientWidth,
                        detailOverflowX: detail.scrollWidth - detail.clientWidth,
                        docOverflowX: document.documentElement.scrollWidth - innerWidth,
                        gridCols: getComputedStyle(body).gridTemplateColumns,
                        listPaneBorderRight: getComputedStyle(listPane).borderRightWidth,
                        listPaneBorderBottom: getComputedStyle(listPane).borderBottomWidth,
                        cardBg: getComputedStyle(card).backgroundColor,
                        titleColor: getComputedStyle(document.querySelector('#verDetail .ver-detail-title')).color,
                        noteDisplay: getComputedStyle(note).display,
                        verZ: getComputedStyle(document.getElementById('verModal')).zIndex,
                        modalZ: getComputedStyle(document.getElementById('modal')).zIndex,
                        text: detailText,
                        imgCount: detail.querySelectorAll('img').length,
                        scriptCount: detail.querySelectorAll('script').length,
                        xss: window.__xss === undefined ? null : String(window.__xss)
                    };
                }"""
            )
            inside_keys = ("card", "listPane", "list", "detail", "restore", "body", "foot")
            inside = all(
                m7[k]["x"] >= -0.5 and m7[k]["y"] >= -0.5 and m7[k]["right"] <= m7["vw"] + 0.5 and m7[k]["bottom"] <= m7["vh"] + 0.5
                for k in inside_keys
            )
            grid_cols = [x for x in (m7["gridCols"] or "").split() if x]
            check(
                "mobile dark version dialog fits viewport without horizontal overflow and uses single-column layout",
                inside and m7["card"]["w"] <= m7["vw"] and m7["card"]["h"] <= m7["vh"]
                and m7["cardOverflowX"] <= 1 and m7["detailOverflowX"] <= 1 and m7["docOverflowX"] <= 1
                and len(grid_cols) == 1 and m7["listPane"]["bottom"] <= m7["detail"]["y"] + 1
                and m7["listPaneBorderRight"] == "0px" and m7["listPaneBorderBottom"] != "0px",
                {"inside": inside, "m": {k: m7[k] for k in ("vw", "vh", "card", "detail", "restore", "foot")}, "overflow": [m7["cardOverflowX"], m7["detailOverflowX"], m7["docOverflowX"]], "cols": m7["gridCols"], "borders": [m7["listPaneBorderRight"], m7["listPaneBorderBottom"]]},
            )
            check(
                "mobile dark version dialog uses readable dark surfaces, hides footer note and preserves z-order",
                rgb_luma(m7["cardBg"]) < 90 and rgb_luma(m7["titleColor"]) > 150
                and m7["noteDisplay"] == "none" and m7["verZ"] == "79" and m7["modalZ"] == "80",
                {"cardBg": m7["cardBg"], "titleColor": m7["titleColor"], "note": m7["noteDisplay"], "z": [m7["verZ"], m7["modalZ"]]},
            )
            check(
                "mobile dialog renders compare content with long text safely wrapped and no XSS markup",
                "只读对比 · 此版本 → 当前文档" in m7["text"] and "修改节点" in m7["text"] and "新增节点" in m7["text"]
                and m7["imgCount"] == 0 and m7["scriptCount"] == 0 and m7["xss"] is None
                and "移动端极长的修改节点标题" in m7["text"],
                {"img": m7["imgCount"], "script": m7["scriptCount"], "xss": m7["xss"]},
            )
            page7.locator("#verCloseBtn").click()
            page7.wait_for_timeout(120)
            check("mobile footer close button dismisses version dialog", page7.locator("#verModal").is_hidden())
            check("section 7 produced no page errors", len(errors7) == 0, errors7)
            ctx7.close()

            browser.close()
    except Exception as exc:
        check("test run completed without unexpected exception", False, repr(exc))
        raise

    passed = sum(1 for _, ok, _ in checks if ok)
    failed = len(checks) - passed
    print(f"\nVERSIONS UI RESULT: {passed} passed, {failed} failed")
    if failed:
        for name, ok, detail in checks:
            if not ok:
                print(f"  FAILED: {name}")
                if detail:
                    print(f"    {detail}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
