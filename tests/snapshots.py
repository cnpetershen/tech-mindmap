#!/usr/bin/env python3
"""Browser acceptance tests for P1 automatic snapshots and persistent versions.

Opens the real single-file ``mindcanvas.html`` offline and verifies:

* IndexedDB schema upgrade to v2 adds a ``snapshots`` store/index while
  preserving existing v1 libraries and active library metadata;
* automatic snapshots before edits, before/after imports (new & replace) and
  after saving, with recorded name, timestamp, source, library id, core and
  full clean document;
* automatic deduplication by per-library content core and the per-library
  retention limit for automatic snapshots (manual versions are never pruned);
* manual version creation via the File menu dialog and ``MindCanvas.versions``
  API, with name / time / source and graceful failure messaging;
* strict per-library snapshot isolation (list/get defaults to active library,
  explicit libraryId access stays scoped, refresh restores history, deleting a
  library removes only its snapshots);
* reserved P2/P3 read interfaces (``MindCanvas.versions.list / get / create /
  flush``) returning lightweight summaries and full records for compare/restore;
* snapshot storage failures (IndexedDB snapshot transaction failure and
  localStorage quota/failure in fallback mode) never block editing, autosave,
  undo/redo, manual creation error handling or page stability;
* localStorage fallback snapshots survive a page reload.

All model-free flows use offline file:// pages; no external network is used.

Usage:
    python -X utf8 tests/snapshots.py
    python -X utf8 tests/snapshots.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/snapshots.py
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
URL = HTML_PATH.resolve().as_uri()
DEFAULT_TITLE = "可观测性工程实践：指标、日志、链路与 SLO"
LEGACY_SAVED = "\u0000legacy"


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
                    let indexes = [];
                    if (db.objectStoreNames.contains('snapshots')) {
                        try {
                            const tx = db.transaction(['snapshots'], 'readonly');
                            indexes = [...tx.objectStore('snapshots').indexNames];
                            await new Promise((res, rej) => { tx.oncomplete = () => res(); tx.onerror = () => rej(tx.error); tx.onabort = () => rej(tx.error); });
                        } catch (e) { indexes = []; }
                    }
                    return {
                        version: db.version,
                        stores: [...db.objectStoreNames],
                        indexes,
                        libs,
                        meta,
                        snapshots,
                        snapshotsError,
                        activeId: (meta.find(x => x.key === 'activeId') || {}).value || null
                    };
                } finally { db.close(); }
            }"""
        )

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
        page.wait_for_timeout(200)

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
        page.wait_for_timeout(220)

    def open_manager(page) -> None:
        page.locator('[data-act="file"]').click()
        page.wait_for_timeout(100)
        page.locator("#menu button", has_text="知识库管理…").click()
        page.wait_for_function("() => !document.getElementById('libModal').hidden", timeout=5000)
        page.wait_for_timeout(160)

    def switch_to(page, name: str) -> None:
        if page.locator("#libModal").is_hidden():
            open_manager(page)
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
        page.wait_for_timeout(260)

    def open_manual_dialog(page) -> None:
        page.locator('[data-act="file"]').click()
        page.wait_for_timeout(100)
        page.locator("#menu button", has_text="创建版本快照…").click()
        page.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
        page.wait_for_timeout(70)

    def submit_manual_name(page, name: str) -> None:
        page.locator("#mInput").fill(name)
        page.locator("#mOk").click()
        page.wait_for_timeout(70)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)

            # ==================================================================
            # 1. IndexedDB v2 snapshot store, edit snapshot, dedupe, manual UI/API
            # ==================================================================
            print("== 1. snapshot store, edit snapshot, dedupe, manual UI/API ==")
            ctx1 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page = ctx1.new_page()
            errors1: list[str] = []
            page.on("pageerror", lambda e: errors1.append(str(e)))
            page.goto(URL, wait_until="load")
            page.wait_for_timeout(1100)
            wait_boot(page)

            raw0 = raw_idb(page)
            lib0 = raw0["activeId"]
            check(
                "IndexedDB upgraded to version 2 with libraries, meta and snapshots stores",
                raw0["version"] == 2 and sorted(raw0["stores"]) == ["libraries", "meta", "snapshots"],
                {"v": raw0["version"], "stores": raw0["stores"]},
            )
            check("snapshots store has a libraryId index", "libraryId" in raw0["indexes"], raw0["indexes"])
            check("fresh boot starts with no snapshots", raw0["snapshots"] == [] and snap_list(page) == [], raw0["snapshots"])
            api_names = page.evaluate("() => Object.fromEntries(Object.entries(MindCanvas.versions || {}).map(([k, v]) => [k, typeof v]))")
            check(
                "MindCanvas.versions reserves list/get/create/flush while keeping API version 2.0",
                page.evaluate("() => MindCanvas.version") == "2.0"
                and all(api_names.get(k) == "function" for k in ("list", "get", "create", "flush")),
                api_names,
            )

            base_title = doc(page)["meta"]["title"]
            orig_s1 = node_text(doc(page), "s1")
            edit_node(page, "s1", "P1 快照测试 v1")
            snap_flush(page)
            raw_edit = raw_idb(page)
            snaps1 = snap_list(page)
            check(
                "editing a node automatically creates one before-edit snapshot bound to active library",
                len(snaps1) == 1 and snaps1[0]["libraryId"] == lib0 and snaps1[0]["kind"] == "auto"
                and snaps1[0]["source"] == "before-edit" and isinstance(snaps1[0]["name"], str) and len(snaps1[0]["name"]) > 0
                and "编辑前" in snaps1[0]["name"] and isinstance(snaps1[0]["createdAt"], (int, float)) and snaps1[0]["createdAt"] > 0
                and snaps1[0]["stats"].get("nodes", 0) > 0 and isinstance(snaps1[0].get("core"), str) and len(snaps1[0]["core"]) > 0,
                snaps1,
            )
            check(
                "snapshot list summary is lightweight while get returns full document for compare/restore",
                "doc" not in snaps1[0] and len(raw_edit["snapshots"]) == 1,
                list(snaps1[0].keys()),
            )
            snap1 = snap_get(page, snaps1[0]["id"])
            check(
                "before-edit snapshot preserves pre-edit document and original title, isolated from current data",
                snap1 and snap1["doc"]["meta"]["title"] == base_title and node_text(snap1["doc"], "s1") == orig_s1
                and snap1["doc"]["format"] == "mindcanvas" and snap1["libraryId"] == lib0,
                snap1 and node_text(snap1["doc"], "s1"),
            )
            check(
                "current document has the edit and dirty state while snapshot is unchanged",
                node_text(doc(page), "s1") == "P1 快照测试 v1" and state(page)["dirty"] is True
                and node_text(snap_get(page, snaps1[0]["id"])["doc"], "s1") == orig_s1,
            )
            page.keyboard.press("Control+z")
            page.wait_for_timeout(240)
            check(
                "undo still restores pre-edit state without altering snapshots",
                node_text(doc(page), "s1") == orig_s1 and len(snap_list(page)) == 1,
            )
            page.keyboard.press("Control+y")
            page.wait_for_timeout(240)
            check(
                "redo still restores edited state without creating duplicate snapshots",
                node_text(doc(page), "s1") == "P1 快照测试 v1" and len(snap_list(page)) == 1,
            )

            # Deduplicate auto snapshots by core: undo then make same edit again.
            page.keyboard.press("Control+z")
            page.wait_for_timeout(240)
            edit_node(page, "s1", "P1 快照测试 v1")
            snap_flush(page)
            snaps_dedupe = snap_list(page)
            check(
                "auto snapshot deduplicates identical latest core after undo/re-edit",
                len(snaps_dedupe) == 1 and snaps_dedupe[0]["id"] == snaps1[0]["id"],
                snaps_dedupe,
            )

            # View-only commits must not create content snapshots.
            page.evaluate("() => { const a = document.querySelector('[data-act=collapse]'); if (a) a.click(); }")
            page.wait_for_timeout(120)
            page.evaluate("() => { const a = document.querySelector('[data-act=expand]'); if (a) a.click(); }")
            page.wait_for_timeout(120)
            snap_flush(page)
            check(
                "view-only collapse/expand commits do not create snapshots",
                len(snap_list(page)) == 1,
                snap_list(page),
            )

            # Manual UI creation with custom name.
            clear_toast(page)
            open_manual_dialog(page)
            dlg = page.evaluate(
                """() => ({
                    title: document.getElementById('mTitle').textContent,
                    inputHidden: document.getElementById('mInput').hidden,
                    prefill: document.getElementById('mInput').value
                })"""
            )
            check(
                "file menu exposes manual version dialog prefilled with a non-empty default name",
                dlg["title"] == "创建版本快照" and dlg["inputHidden"] is False and len(dlg["prefill"]) > 0 and "手动版本" in dlg["prefill"],
                dlg,
            )
            submit_manual_name(page, "里程碑版本")
            t_manual = wait_toast(page, "已创建版本", err=False)
            snap_flush(page)
            snaps_manual = snap_list(page)
            manual1 = snaps_manual[0] if snaps_manual else {}
            check(
                "manual UI version records name, timestamp, source and keeps newest-first ordering",
                len(snaps_manual) == 2 and manual1.get("name") == "里程碑版本" and manual1.get("kind") == "manual"
                and manual1.get("source") == "manual" and manual1.get("libraryId") == lib0
                and manual1.get("createdAt", 0) >= snaps1[0]["createdAt"] and "里程碑版本" in t_manual,
                {"toast": t_manual, "list": snaps_manual},
            )
            manual1_full = snap_get(page, manual1["id"])
            check(
                "manual version stores current full document including later edits",
                manual1_full and manual1_full["kind"] == "manual" and node_text(manual1_full["doc"], "s1") == "P1 快照测试 v1"
                and manual1_full["doc"]["meta"]["title"] == base_title,
                manual1_full and node_text(manual1_full["doc"], "s1"),
            )
            check(
                "manual snapshot creation leaves current document, dirty state and undo history untouched",
                node_text(doc(page), "s1") == "P1 快照测试 v1" and state(page)["dirty"] is True,
            )
            page.keyboard.press("Control+z")
            page.wait_for_timeout(220)
            page.keyboard.press("Control+y")
            page.wait_for_timeout(220)
            check(
                "undo/redo still operate after manual snapshot creation",
                node_text(doc(page), "s1") == "P1 快照测试 v1",
            )

            # Empty manual name rejected with error toast, list unchanged.
            clear_toast(page)
            open_manual_dialog(page)
            submit_manual_name(page, "   ")
            t_empty = wait_toast(page, "版本名称不能为空", err=True)
            snap_flush(page)
            check(
                "manual version rejects empty names without changing snapshot list",
                len(snap_list(page)) == 2 and "版本名称不能为空" in t_empty,
                {"toast": t_empty, "count": len(snap_list(page))},
            )

            # API creation.
            api_rec = snap_create(page, "API 版本")
            snap_flush(page)
            snaps_api = snap_list(page)
            check(
                "MindCanvas.versions.create creates a named manual version and returns full record",
                api_rec and api_rec.get("name") == "API 版本" and api_rec.get("kind") == "manual"
                and api_rec.get("source") == "manual" and api_rec.get("libraryId") == lib0 and "doc" in api_rec,
                api_rec,
            )
            check(
                "API-created manual version appears newest-first and is retrievable by id",
                len(snaps_api) == 3 and snaps_api[0]["name"] == "API 版本"
                and snap_get(page, api_rec["id"])["doc"]["meta"]["title"] == base_title,
                snaps_api,
            )
            check("section 1 produced no page errors", len(errors1) == 0, errors1)
            ctx1.close()

            # ==================================================================
            # 2. Retention policy: 20 auto snapshots per library, manual kept
            # ==================================================================
            print("== 2. automatic snapshot retention limit & manual preservation ==")
            ctx2 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page2 = ctx2.new_page()
            errors2: list[str] = []
            page2.on("pageerror", lambda e: errors2.append(str(e)))
            page2.goto(URL, wait_until="load")
            page2.wait_for_timeout(1100)
            wait_boot(page2)
            lib2 = raw_idb(page2)["activeId"]
            init_layout = page2.evaluate("() => MindCanvas.getLayout()")
            manual_old = snap_create(page2, "保留最早的手动版本")
            snap_flush(page2)
            check("retention baseline has one manual snapshot", manual_old and len(snap_list(page2)) == 1)

            cycle_res = page2.evaluate(
                """async (n) => {
                    const seq = ['right', 'mindmap', 'org', 'logic', 'fishbone', 'timeline'];
                    let last = MindCanvas.getLayout();
                    for (let i = 0; i < n; i++) {
                        const next = seq.find(x => x !== last);
                        MindCanvas.setLayout(next);
                        last = next;
                    }
                    await MindCanvas.versions.flush();
                    return {layout: MindCanvas.getLayout(), list: await MindCanvas.versions.list()};
                }""",
                25,
            )
            snap_flush(page2)
            snaps_ret = snap_list(page2)
            autos_ret = [s for s in snaps_ret if s["kind"] == "auto"]
            manuals_ret = [s for s in snaps_ret if s["kind"] == "manual"]
            raw_ret = raw_idb(page2)
            check(
                "automatic snapshots are capped at 20 per library while manual versions are preserved",
                len(autos_ret) == 20 and len(manuals_ret) == 1 and len(snaps_ret) == 21
                and manuals_ret[0]["id"] == manual_old["id"] and all(s["source"] == "before-edit" for s in autos_ret)
                and len(raw_ret["snapshots"]) == 21,
                {"auto": len(autos_ret), "manual": len(manuals_ret), "total": len(snaps_ret), "raw": len(raw_ret["snapshots"])},
            )
            check(
                "pruned autos are the oldest while newest autos remain and sorted descending",
                len(autos_ret) == 20 and all(autos_ret[i]["createdAt"] >= autos_ret[i + 1]["createdAt"] for i in range(len(autos_ret) - 1))
                and autos_ret[0]["createdAt"] > manual_old["createdAt"] and snaps_ret[-1]["id"] == manual_old["id"],
                [autos_ret[0]["createdAt"], autos_ret[-1]["createdAt"], manual_old["createdAt"]],
            )
            old_manual_full = snap_get(page2, manual_old["id"])
            check(
                "old manual snapshot document and stats survive retention pruning intact",
                old_manual_full and old_manual_full["doc"]["layout"] == init_layout
                and old_manual_full["doc"]["meta"]["title"] == DEFAULT_TITLE and old_manual_full["stats"]["nodes"] > 0,
                old_manual_full and old_manual_full["doc"]["layout"],
            )
            check(
                "retention snapshots remain isolated to their library and current doc still editable",
                all(s["libraryId"] == lib2 for s in snaps_ret) and state(page2)["dirty"] is True
                and cycle_res["layout"] == page2.evaluate("() => MindCanvas.getLayout()"),
            )
            check("section 2 produced no page errors", len(errors2) == 0, errors2)
            ctx2.close()

            # ==================================================================
            # 3. Import triggers, library isolation, refresh restore, delete cleanup
            # ==================================================================
            print("== 3. import triggers, library isolation, refresh persistence, delete cleanup ==")
            ctx3 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page3 = ctx3.new_page()
            errors3: list[str] = []
            page3.on("pageerror", lambda e: errors3.append(str(e)))
            page3.goto(URL, wait_until="load")
            page3.wait_for_timeout(1100)
            wait_boot(page3)
            raw3_0 = raw_idb(page3)
            id_a = raw3_0["activeId"]
            check("isolation baseline library A has no snapshots", raw3_0["snapshots"] == [])

            doc_b = {
                "format": "mindcanvas", "version": 1,
                "meta": {"title": "隔离测试 B", "custom": "keep-b"},
                "layout": "right",
                "root": {"id": "b-root", "text": "B 根", "children": [{"id": "b-child", "text": "B 子节点", "note": "B 备注"}]},
                "relations": [],
            }
            import_json_new(page3, "library-b.json", doc_b)
            snap_flush(page3)
            raw3_1 = raw_idb(page3)
            id_b = raw3_1["activeId"]
            libs3 = {r["id"]: r for r in raw3_1["libs"]}
            before_import = next((s for s in raw3_1["snapshots"] if s["libraryId"] == id_a and s["source"] == "before-import"), None)
            after_import = next((s for s in raw3_1["snapshots"] if s["libraryId"] == id_b and s["source"] == "after-import"), None)
            check(
                "new-library import creates before-import snapshot on old library and after-import on new library",
                len(raw3_1["libs"]) == 2 and len(raw3_1["snapshots"]) == 2 and id_b != id_a
                and before_import is not None and after_import is not None
                and before_import["doc"]["meta"]["title"] == DEFAULT_TITLE
                and before_import["doc"]["root"]["id"] == raw3_0["libs"][0]["doc"]["root"]["id"]
                and after_import["doc"]["meta"]["title"] == "隔离测试 B"
                and after_import["doc"]["root"]["id"] == "b-root"
                and "导入前" in before_import["name"] and "导入后" in after_import["name"],
                {"snapshots": [(s["libraryId"], s["source"]) for s in raw3_1["snapshots"]], "active": id_b},
            )
            list_b0 = snap_list(page3)
            check(
                "active library list exposes only its own after-import snapshot",
                len(list_b0) == 1 and list_b0[0]["id"] == after_import["id"] and list_b0[0]["libraryId"] == id_b,
                list_b0,
            )
            check(
                "get defaults to active library so cross-library snapshot id is not readable without explicit id",
                snap_get(page3, before_import["id"]) is None
                and snap_get(page3, after_import["id"], id_a) is None
                and snap_get(page3, before_import["id"], id_a)["doc"]["meta"]["title"] == DEFAULT_TITLE
                and len(snap_list(page3, id_a)) == 1 and snap_list(page3, id_a)[0]["id"] == before_import["id"],
            )

            manual_b = snap_create(page3, "B 手动版本")
            snap_flush(page3)
            list_b = snap_list(page3)
            check(
                "manual version in B stays bound to B and does not leak into A",
                manual_b and manual_b["libraryId"] == id_b and len(list_b) == 2
                and list_b[0]["id"] == manual_b["id"] and len(snap_list(page3, id_a)) == 1,
                list_b,
            )

            # Switch to A.
            switch_to(page3, DEFAULT_TITLE)
            snap_flush(page3)
            list_a0 = snap_list(page3)
            check(
                "switching to library A exposes only A snapshots and hides B snapshots",
                len(list_a0) == 1 and list_a0[0]["id"] == before_import["id"] and list_a0[0]["libraryId"] == id_a
                and snap_get(page3, manual_b["id"]) is None and snap_get(page3, after_import["id"]) is None
                and snap_get(page3, manual_b["id"], id_b)["name"] == "B 手动版本",
                list_a0,
            )
            manual_a = snap_create(page3, "A 手动版本")
            snap_flush(page3)
            list_a = snap_list(page3)
            list_b_explicit = snap_list(page3, id_b)
            check(
                "manual versions created after switching are isolated per active library",
                manual_a and manual_a["libraryId"] == id_a and len(list_a) == 2 and list_a[0]["id"] == manual_a["id"]
                and len(list_b_explicit) == 2 and [x["id"] for x in list_b_explicit] == [manual_b["id"], after_import["id"]],
                {"a": [x["name"] for x in list_a], "b": [x["name"] for x in list_b_explicit]},
            )

            # Refresh and verify persistence/isolation.
            ids_a_before = [x["id"] for x in list_a]
            names_a_before = [x["name"] for x in list_a]
            ids_b_before = [x["id"] for x in list_b_explicit]
            page3.reload(wait_until="load")
            page3.wait_for_timeout(1100)
            wait_boot(page3)
            snap_flush(page3)
            raw3_2 = raw_idb(page3)
            list_a_re = snap_list(page3)
            list_b_re = snap_list(page3, id_b)
            check(
                "refresh restores active library, snapshot ids/names/order and full snapshot documents",
                raw3_2["activeId"] == id_a and [x["id"] for x in list_a_re] == ids_a_before
                and [x["name"] for x in list_a_re] == names_a_before and len(raw3_2["snapshots"]) == 4
                and snap_get(page3, manual_a["id"])["doc"]["meta"]["title"] == DEFAULT_TITLE
                and snap_get(page3, manual_b["id"]) is None
                and snap_get(page3, manual_b["id"], id_b)["doc"]["root"]["id"] == "b-root",
                {"active": raw3_2["activeId"], "a": [x["name"] for x in list_a_re], "raw": len(raw3_2["snapshots"])},
            )
            check(
                "snapshots for non-active library remain isolated after refresh",
                [x["id"] for x in list_b_re] == ids_b_before and snap_list(page3, id_a) == list_a_re
                and doc(page3)["meta"]["title"] == DEFAULT_TITLE and state(page3)["dirty"] is False,
                {
                    "b_ids": [x["id"] for x in list_b_re], "b_before": ids_b_before,
                    "a_after": snap_list(page3, id_a), "a_saved": list_a_re,
                    "title": doc(page3)["meta"]["title"], "dirty": state(page3)["dirty"],
                },
            )

            # Delete library B removes only B snapshots.
            open_manager(page3)
            deleted = page3.evaluate(
                """() => {
                    const it = [...document.querySelectorAll('#libList .lib-item')].find(x => (x.querySelector('.lib-name')?.textContent || '') === '隔离测试 B');
                    const btn = it && it.querySelector('[data-lib-act="delete"]');
                    if (!btn) return false;
                    btn.click();
                    return true;
                }"""
            )
            page3.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            clear_toast(page3)
            page3.locator("#mOk").click()
            wait_toast(page3, "已删除知识库", err=False)
            page3.wait_for_timeout(340)
            snap_flush(page3)
            raw3_3 = raw_idb(page3)
            check(
                "deleting a library removes its snapshots while preserving other libraries' snapshots",
                deleted and len(raw3_3["libs"]) == 1 and [r["id"] for r in raw3_3["libs"]] == [id_a]
                and len(raw3_3["snapshots"]) == 2 and all(s["libraryId"] == id_a for s in raw3_3["snapshots"])
                and snap_list(page3, id_b) == [] and snap_get(page3, manual_b["id"], id_b) is None
                and [x["id"] for x in snap_list(page3)] == ids_a_before,
                {"libs": [r["id"] for r in raw3_3["libs"]], "snaps": [(s["libraryId"], s["source"]) for s in raw3_3["snapshots"]]},
            )
            check("section 3 produced no page errors", len(errors3) == 0, errors3)
            ctx3.close()

            # ==================================================================
            # 4. JSON replace current library triggers before/after import snapshots
            # ==================================================================
            print("== 4. replace-current-library import snapshots ==")
            ctx4 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page4 = ctx4.new_page()
            errors4: list[str] = []
            page4.on("pageerror", lambda e: errors4.append(str(e)))
            page4.goto(URL, wait_until="load")
            page4.wait_for_timeout(1100)
            wait_boot(page4)
            raw4_0 = raw_idb(page4)
            lib4 = raw4_0["activeId"]
            old_doc4 = doc(page4)
            replace_doc = {
                "format": "mindcanvas", "version": 1,
                "meta": {"title": "替换后的文档"},
                "layout": "logic",
                "root": {"id": "rep-root", "text": "替换根", "children": [{"id": "rep-child", "text": "替换子节点"}]},
                "relations": [],
            }
            clear_toast(page4)
            upload_file(page4, "replace.json", json.dumps(replace_doc, ensure_ascii=False))
            wait_json_choice(page4)
            page4.locator("#jsonImportReplace").check()
            page4.locator("#jsonImportOk").click()
            page4.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page4.locator("#mOk").click()
            wait_toast(page4, "已替换当前知识库", err=False)
            page4.wait_for_timeout(280)
            snap_flush(page4)
            raw4_1 = raw_idb(page4)
            snaps4 = snap_list(page4)
            src4 = [s["source"] for s in snaps4]
            check(
                "confirmed JSON replace creates before-import and after-import snapshots inside same library",
                len(raw4_1["libs"]) == 1 and raw4_1["activeId"] == lib4 and len(snaps4) == 2
                and src4 == ["after-import", "before-import"] and all(s["libraryId"] == lib4 for s in snaps4),
                {"sources": src4, "libs": len(raw4_1["libs"]), "active": raw4_1["activeId"]},
            )
            before4 = snap_get(page4, snaps4[1]["id"])
            after4 = snap_get(page4, snaps4[0]["id"])
            current4 = doc(page4)
            check(
                "before-import snapshot holds overwritten document; after-import matches replaced document",
                before4 and canon(before4["doc"]) == canon(old_doc4)
                and after4 and after4["doc"]["meta"]["title"] == "替换后的文档"
                and node_text(after4["doc"], "rep-child") == "替换子节点"
                and canon(after4["doc"]) == canon(current4)
                and state(page4)["dirty"] is False,
                {"beforeTitle": before4 and before4["doc"]["meta"]["title"], "afterTitle": after4 and after4["doc"]["meta"]["title"]},
            )
            check("section 4 produced no page errors", len(errors4) == 0, errors4)
            ctx4.close()

            # ==================================================================
            # 5. Save triggers after-save snapshot without breaking save flow
            # ==================================================================
            print("== 5. after-save snapshot ==")
            ctx5 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True, accept_downloads=True)
            ctx5.add_init_script(script="(() => { try { Object.defineProperty(window, 'showSaveFilePicker', {value: undefined, configurable: true}); } catch {} })();")
            page5 = ctx5.new_page()
            errors5: list[str] = []
            page5.on("pageerror", lambda e: errors5.append(str(e)))
            downloads5: list[str] = []
            page5.on("download", lambda d: (downloads5.append(d.suggested_filename), d.cancel()))
            page5.goto(URL, wait_until="load")
            page5.wait_for_timeout(1100)
            wait_boot(page5)
            lib5 = raw_idb(page5)["activeId"]
            clear_toast(page5)
            page5.keyboard.press("Control+s")
            wait_toast(page5, "已下载", err=False)
            page5.wait_for_timeout(240)
            snap_flush(page5)
            snaps5 = snap_list(page5)
            after_save = snaps5[0] if snaps5 else {}
            check(
                "saving triggers one after-save snapshot bound to active library with current modified doc",
                len(snaps5) == 1 and after_save.get("source") == "after-save" and after_save.get("kind") == "auto"
                and after_save.get("libraryId") == lib5 and "保存后" in after_save.get("name", "")
                and len(downloads5) == 1 and state(page5)["dirty"] is False,
                {"snaps": snaps5, "downloads": downloads5},
            )
            after_save_full = snap_get(page5, after_save.get("id", ""))
            cur5 = doc(page5)
            check(
                "after-save snapshot document matches saved document metadata and state remains clean",
                after_save_full and canon(after_save_full["doc"]) == canon(cur5)
                and after_save_full["doc"]["meta"].get("modified") == cur5["meta"].get("modified")
                and bool(cur5["meta"].get("modified")),
                after_save_full and after_save_full["doc"]["meta"].get("modified"),
            )
            check("section 5 produced no page errors", len(errors5) == 0, errors5)
            ctx5.close()

            # ==================================================================
            # 6. Upgrade from existing v1 database preserves libraries & adds snapshots
            # ==================================================================
            print("== 6. v1 -> v2 IndexedDB upgrade preserves existing library ==")
            seed_doc = {
                "format": "mindcanvas", "version": 1,
                "meta": {"title": "旧版 V1 知识库", "keepV1": "yes"},
                "layout": "right",
                "root": {"id": "v1-root", "text": "旧版根", "children": [{"id": "v1-child", "text": "旧版子节点"}]},
                "relations": [],
            }
            seed_script = """
            (() => {
                try {
                    const seedDoc = %s;
                    const strip = n => {
                        const o = {};
                        for (const k of Object.keys(n)) {
                            if (k === 'collapsed' || k === 'noteCollapsed' || k === 'children') continue;
                            o[k] = n[k];
                        }
                        if (n.children && n.children.length) o.children = n.children.map(strip);
                        return o;
                    };
                    const seedCore = JSON.stringify({meta: seedDoc.meta, layout: seedDoc.layout, root: strip(seedDoc.root), relations: seedDoc.relations || []});
                    const seedLib = {
                        id: 'lib-legacy-v1', name: '旧版 V1 知识库', doc: seedDoc,
                        createdAt: 1700000000000, updatedAt: 1700000001000, dirty: false, savedCore: seedCore
                    };
                    const realOpen = indexedDB.open.bind(indexedDB);
                    let seeding = false;
                    indexedDB.open = function(name, version) {
                        if (name !== 'mindcanvas-libraries' || seeding) return realOpen(name, version);
                        seeding = true;
                        const fake = {result: null, error: null, onupgradeneeded: null, onsuccess: null, onerror: null, onblocked: null};
                        const seedReq = realOpen(name, 1);
                        seedReq.onupgradeneeded = () => {
                            const db = seedReq.result;
                            if (!db.objectStoreNames.contains('libraries')) db.createObjectStore('libraries', {keyPath: 'id'});
                            if (!db.objectStoreNames.contains('meta')) db.createObjectStore('meta', {keyPath: 'key'});
                        };
                        seedReq.onerror = () => { window.__seedError = String(seedReq.error); };
                        seedReq.onsuccess = () => {
                            const db = seedReq.result;
                            const tx = db.transaction(['libraries', 'meta'], 'readwrite');
                            tx.objectStore('libraries').put(seedLib);
                            tx.objectStore('meta').put({key: 'activeId', value: seedLib.id});
                            tx.onerror = () => { window.__seedError = String(tx.error); };
                            tx.oncomplete = () => {
                                db.close();
                                const real = realOpen(name, 2);
                                real.onupgradeneeded = () => {
                                    fake.result = real.result;
                                    if (typeof fake.onupgradeneeded === 'function') fake.onupgradeneeded.call(fake, {target: fake});
                                };
                                real.onsuccess = () => {
                                    fake.result = real.result;
                                    if (typeof fake.onsuccess === 'function') fake.onsuccess.call(fake, {target: fake});
                                };
                                real.onerror = () => {
                                    fake.error = real.error;
                                    if (typeof fake.onerror === 'function') fake.onerror.call(fake, {target: fake});
                                };
                                real.onblocked = () => {
                                    if (typeof fake.onblocked === 'function') fake.onblocked.call(fake, {target: fake});
                                };
                            };
                        };
                        return fake;
                    };
                } catch (e) { window.__seedError = String(e); }
            })();
            """ % json.dumps(seed_doc, ensure_ascii=False)
            ctx6 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            ctx6.add_init_script(script=seed_script)
            page6 = ctx6.new_page()
            errors6: list[str] = []
            page6.on("pageerror", lambda e: errors6.append(str(e)))
            page6.goto(URL, wait_until="load")
            page6.wait_for_timeout(1200)
            wait_boot(page6)
            raw6 = raw_idb(page6)
            check(
                "v1 database upgrades to v2 with snapshots store while keeping seeded library and activeId",
                raw6["version"] == 2 and sorted(raw6["stores"]) == ["libraries", "meta", "snapshots"]
                and raw6["activeId"] == "lib-legacy-v1" and len(raw6["libs"]) == 1
                and raw6["libs"][0]["id"] == "lib-legacy-v1" and raw6["libs"][0]["name"] == "旧版 V1 知识库"
                and raw6["libs"][0]["createdAt"] == 1700000000000
                and raw6["libs"][0]["doc"]["meta"].get("keepV1") == "yes"
                and raw6["snapshots"] == [],
                {"v": raw6["version"], "stores": raw6["stores"], "libs": len(raw6["libs"]), "active": raw6["activeId"]},
            )
            check(
                "upgraded library loads with original content and clean state; no seed error",
                doc(page6)["meta"]["title"] == "旧版 V1 知识库" and node_text(doc(page6), "v1-child") == "旧版子节点"
                and state(page6)["dirty"] is False and not page6.evaluate("() => window.__seedError || ''"),
                {"title": doc(page6)["meta"]["title"], "dirty": state(page6)["dirty"], "seedError": page6.evaluate("() => window.__seedError || ''")},
            )
            edit_node(page6, "v1-child", "旧版子节点（V2 编辑）")
            snap_flush(page6)
            snaps6 = snap_list(page6)
            check(
                "upgraded library can create snapshots bound to its preserved library id",
                len(snaps6) == 1 and snaps6[0]["libraryId"] == "lib-legacy-v1" and snaps6[0]["source"] == "before-edit"
                and node_text(snap_get(page6, snaps6[0]["id"])["doc"], "v1-child") == "旧版子节点",
                snaps6,
            )
            check("section 6 produced no page errors", len(errors6) == 0, errors6)
            ctx6.close()

            # ==================================================================
            # 7a. IndexedDB snapshot write failure never blocks editing/autosave
            # ==================================================================
            print("== 7a. IndexedDB snapshot failure isolation ==")
            fail_idb_script = """
            (() => {
                try {
                    const orig = IDBDatabase.prototype.transaction;
                    IDBDatabase.prototype.transaction = function(stores, mode, ...rest) {
                        const names = Array.isArray(stores) ? stores : [stores];
                        if (names.includes('snapshots')) throw new Error('simulated snapshot transaction failure');
                        return orig.call(this, stores, mode, ...rest);
                    };
                } catch (e) { window.__txPatchError = String(e); }
            })();
            """
            ctx7 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            ctx7.add_init_script(script=fail_idb_script)
            page7 = ctx7.new_page()
            errors7: list[str] = []
            page7.on("pageerror", lambda e: errors7.append(str(e)))
            page7.goto(URL, wait_until="load")
            page7.wait_for_timeout(1200)
            wait_boot(page7)
            raw7_0 = raw_idb(page7)
            lib7 = raw7_0["activeId"]
            orig7 = node_text(doc(page7), "s1")
            edit_node(page7, "s1", "快照写入失败仍可编辑")
            page7.wait_for_timeout(280)
            snap_flush(page7)
            raw7_1 = raw_idb(page7)
            rec7 = next((r for r in raw7_1["libs"] if r["id"] == lib7), {})
            check(
                "snapshot transaction failure is caught while editing and library autosave still persist",
                len(raw7_1["libs"]) == 1 and raw7_1["snapshots"] == []
                and node_text(doc(page7), "s1") == "快照写入失败仍可编辑" and state(page7)["dirty"] is True
                and node_text(rec7.get("doc", {}), "s1") == "快照写入失败仍可编辑" and rec7.get("dirty") is True,
                {"snapError": raw7_1.get("snapshotsError"), "dirty": state(page7)["dirty"], "persisted": node_text(rec7.get("doc", {}), "s1")},
            )
            fail_list = snap_list(page7)
            fail_create = snap_create(page7, "失败的手动版本")
            snap_flush(page7)
            check(
                "snapshot API list/create fail gracefully and resolve without throwing",
                fail_list == [] and fail_create is None,
                {"list": fail_list, "create": fail_create},
            )
            page7.keyboard.press("Control+z")
            page7.wait_for_timeout(240)
            check("undo still works after snapshot failure", node_text(doc(page7), "s1") == orig7)
            page7.keyboard.press("Control+y")
            page7.wait_for_timeout(240)
            check(
                "redo still works after snapshot failure and dirty state is preserved",
                node_text(doc(page7), "s1") == "快照写入失败仍可编辑" and state(page7)["dirty"] is True,
            )
            clear_toast(page7)
            open_manual_dialog(page7)
            submit_manual_name(page7, "UI 失败版本")
            t_fail = wait_toast(page7, "创建版本失败，当前编辑不受影响", err=True)
            page7.wait_for_timeout(160)
            check(
                "manual version failure shows non-blocking error toast and leaves editing intact",
                "创建版本失败，当前编辑不受影响" in t_fail
                and node_text(doc(page7), "s1") == "快照写入失败仍可编辑" and state(page7)["dirty"] is True
                and snap_list(page7) == [],
                {"toast": t_fail, "dirty": state(page7)["dirty"]},
            )
            check(
                "snapshot failure path produces no page errors or unhandled rejections",
                len(errors7) == 0 and not page7.evaluate("() => window.__txPatchError || ''"),
                {"errors": errors7, "patch": page7.evaluate("() => window.__txPatchError || ''")},
            )
            ctx7.close()

            # ==================================================================
            # 7b. Fallback localStorage snapshot failure isolation
            # ==================================================================
            print("== 7b. localStorage fallback snapshot failure isolation ==")
            fail_fb_script = """
            (() => {
                try { Object.defineProperty(window, 'indexedDB', {value: undefined, configurable: true}); } catch {}
                const origSet = Storage.prototype.setItem;
                Storage.prototype.setItem = function(k, v) {
                    if (k === 'mindcanvas.snapshots.fallback.v1') throw new Error('simulated localStorage quota failure');
                    return origSet.call(this, k, v);
                };
            })();
            """
            ctx8 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            ctx8.add_init_script(script=fail_fb_script)
            page8 = ctx8.new_page()
            errors8: list[str] = []
            page8.on("pageerror", lambda e: errors8.append(str(e)))
            page8.goto(URL, wait_until="load")
            page8.wait_for_timeout(1100)
            wait_boot(page8)
            orig8 = node_text(doc(page8), "s1")
            edit_node(page8, "s1", "回退快照失败仍可编辑")
            page8.wait_for_timeout(260)
            snap_flush(page8)
            fb8 = page8.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1') || 'null')")
            fb_lib = (fb8 or {}).get("libs", [{}])[0] if fb8 and fb8.get("libs") else {}
            check(
                "fallback snapshot write failure is caught while fallback library autosave and editing survive",
                fb8 and len(fb8.get("libs", [])) == 1
                and node_text(fb_lib.get("doc", {}), "s1") == "回退快照失败仍可编辑" and fb_lib.get("dirty") is True
                and node_text(doc(page8), "s1") == "回退快照失败仍可编辑" and state(page8)["dirty"] is True
                and page8.evaluate("() => localStorage.getItem('mindcanvas.snapshots.fallback.v1')") is None,
                {"fbDirty": fb_lib.get("dirty"), "docText": node_text(doc(page8), "s1")},
            )
            fb_list = snap_list(page8)
            fb_create = snap_create(page8, "回退失败版本")
            snap_flush(page8)
            check(
                "fallback snapshot API reports empty list/null creation without throwing on storage failure",
                fb_list == [] and fb_create is None,
                {"list": fb_list, "create": fb_create},
            )
            page8.keyboard.press("Control+z")
            page8.wait_for_timeout(240)
            check("fallback undo works after snapshot failure", node_text(doc(page8), "s1") == orig8)
            page8.keyboard.press("Control+y")
            page8.wait_for_timeout(240)
            check(
                "fallback redo works after snapshot failure and current state stays dirty",
                node_text(doc(page8), "s1") == "回退快照失败仍可编辑" and state(page8)["dirty"] is True,
            )
            check("section 7b produced no page errors", len(errors8) == 0, errors8)
            ctx8.close()

            # ==================================================================
            # 7c. Fallback snapshots work and persist across reload when storage is healthy
            # ==================================================================
            print("== 7c. fallback snapshot persistence across reload ==")
            ctx9 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            ctx9.add_init_script(script="(() => { try { Object.defineProperty(window, 'indexedDB', {value: undefined, configurable: true}); } catch {} })();")
            page9 = ctx9.new_page()
            errors9: list[str] = []
            page9.on("pageerror", lambda e: errors9.append(str(e)))
            page9.goto(URL, wait_until="load")
            page9.wait_for_timeout(1100)
            wait_boot(page9)
            fb9 = page9.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1') || 'null')")
            fb_lib9 = fb9["libs"][0]
            orig9 = node_text(doc(page9), "s1")
            edit_node(page9, "s1", "回退模式快照编辑")
            snap_flush(page9)
            snaps9 = snap_list(page9)
            check(
                "fallback mode stores automatic snapshots under separate localStorage key bound to library id",
                len(snaps9) == 1 and snaps9[0]["libraryId"] == fb_lib9["id"] and snaps9[0]["source"] == "before-edit"
                and page9.evaluate("() => !!localStorage.getItem('mindcanvas.snapshots.fallback.v1')"),
                snaps9,
            )
            fb_snap_id = snaps9[0]["id"] if snaps9 else ""
            fb_snap_doc = snap_get(page9, fb_snap_id)
            fb_saved_s1 = page9.evaluate(
                """() => {
                    const fb = JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1') || 'null');
                    const find = n => {
                        if (!n) return null;
                        if (n.id === 's1') return n.text;
                        for (const c of (n.children || [])) { const r = find(c); if (r != null) return r; }
                        return null;
                    };
                    return fb && fb.libs && fb.libs[0] ? find(fb.libs[0].doc.root) : null;
                }"""
            )
            check(
                "fallback snapshot preserves pre-edit doc while fallback library persists edit",
                fb_snap_doc and node_text(fb_snap_doc["doc"], "s1") == orig9
                and fb_saved_s1 == "回退模式快照编辑",
                {"snap": fb_snap_doc and node_text(fb_snap_doc["doc"], "s1"), "saved": fb_saved_s1},
            )
            page9.reload(wait_until="load")
            page9.wait_for_timeout(1100)
            wait_boot(page9)
            snap_flush(page9)
            snaps9_re = snap_list(page9)
            check(
                "fallback snapshots persist and remain isolated after page reload",
                len(snaps9_re) == 1 and snaps9_re[0]["id"] == fb_snap_id and snaps9_re[0]["libraryId"] == fb_lib9["id"]
                and snap_get(page9, fb_snap_id)["doc"]["root"]["id"] == fb_snap_doc["doc"]["root"]["id"],
                snaps9_re,
            )
            check("section 7c produced no page errors", len(errors9) == 0, errors9)
            ctx9.close()

            browser.close()
    except Exception as exc:
        check("test run completed without unexpected exception", False, repr(exc))
        raise

    passed = sum(1 for _, ok, _ in checks if ok)
    failed = len(checks) - passed
    print(f"\nSNAPSHOTS RESULT: {passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
