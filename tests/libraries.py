#!/usr/bin/env python3
"""Browser acceptance tests for P0 multi-library storage and import protection.

Opens the real single-file ``mindcanvas.html`` offline and verifies:

* independent IndexedDB-backed libraries (id / name / doc / timestamps), manager
  UI, rename/delete, and refresh restoration;
* import protection: JSON defaults to a new library, JSON replacement requires a
  secondary confirmation (cancel/ESC leave the current library untouched), and
  PDF / DOCX / Markdown / TXT / OPML / XML imports always create a new library
  without overwriting or discarding the current library;
* safe migration of legacy ``mindcanvas.draft.v1`` / ``mindcanvas.autosave``:
  legacy keys are only removed after a successful IndexedDB write, and remain
  intact (with recovery) in localStorage fallback or write-failure cases;
* per-library undo/redo history isolation and reset on fresh reload;
* Copilot reset on library switch (messages/proposals/context cleared, in-flight
  stream aborted, config and session key kept) and context built from the
  currently active library only;
* desktop/mobile manager & JSON choice modal layout in light/dark themes.

Usage:
    python -X utf8 tests/libraries.py
    python -X utf8 tests/libraries.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/libraries.py
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
FIX = ROOT / "tests" / "fixtures" / "import"
ART = ROOT / "tests" / "artifacts"
URL = HTML_PATH.resolve().as_uri()
DEFAULT_TITLE = "可观测性工程实践：指标、日志、链路与 SLO"
LEGACY_SAVED = "\u0000legacy"
COPILOT_SECRET = "sk-p0-libraries-secret-1234567890"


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


def start_mock_server():
    state = {"posts": [], "lock": threading.Lock(), "seq": 0}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Accept")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Max-Age", "600")

        def _chunk(self, data: bytes):
            self.wfile.write(("%X\r\n" % len(data)).encode("ascii") + data + b"\r\n")
            self.wfile.flush()

        def _end(self):
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode("utf-8"))
            except Exception:
                body = None
            with state["lock"]:
                state["seq"] += 1
                seq = state["seq"]
                state["posts"].append({
                    "path": self.path,
                    "authorization": self.headers.get("Authorization", ""),
                    "body": body,
                    "seq": seq,
                })
            if not self.path.split("?", 1)[0].endswith("/chat/completions") or not isinstance(body, dict):
                raw_resp = b'{"error":{"message":"bad request"}}'
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw_resp)))
                self._cors()
                self.end_headers()
                self.wfile.write(raw_resp)
                return
            messages = body.get("messages") or []
            last = ""
            for m in reversed(messages):
                if isinstance(m, dict) and m.get("role") == "user":
                    last = str(m.get("content", ""))
                    break
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self._cors()
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                if last.startswith("SLOW"):
                    self._chunk('data: {"choices":[{"delta":{"content":"慢速片段一"}}]}\n\n'.encode("utf-8"))
                    time.sleep(1.25)
                    self._chunk(('data: ' + json.dumps({"choices": [{"delta": {"content": "慢速片段二"}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self._chunk(b"data: [DONE]\n\n")
                else:
                    reply = "当前知识库回答-" + str(seq)
                    self._chunk(('data: ' + json.dumps({"choices": [{"delta": {"content": reply[:4]}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    time.sleep(0.03)
                    self._chunk(('data: ' + json.dumps({"choices": [{"delta": {"content": reply[4:]}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self._chunk(b"data: [DONE]\n\n")
                self._end()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass

    class QuietServer(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            exc = sys.exc_info()[1]
            if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
                return
            super().handle_error(request, client_address)

    server = QuietServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, state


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

    def poll(fn, pred, label: str, timeout: float = 8.0, interval: float = 0.05):
        end = time.time() + timeout
        val = fn()
        while not pred(val) and time.time() < end:
            time.sleep(interval)
            val = fn()
        if not pred(val):
            raise AssertionError(f"timeout waiting for {label}: {val!r}")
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
        # The app runtime is wrapped in an IIFE; wait for boot persistence to settle.
        page.wait_for_timeout(240)

    def flush(page) -> None:
        # IndexedDB persistence is queued asynchronously after saveDraft/undo/commit.
        page.wait_for_timeout(260)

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
                    const snapshots = db.objectStoreNames.contains('snapshots') ? await readAll('snapshots') : [];
                    return {
                        stores: [...db.objectStoreNames],
                        libs,
                        meta,
                        snapshots,
                        activeId: (meta.find(x => x.key === 'activeId') || {}).value || null
                    };
                } finally { db.close(); }
            }"""
        )

    def libs_by_id(raw: dict) -> dict[str, dict]:
        return {r["id"]: r for r in raw.get("libs", []) if isinstance(r, dict) and r.get("id")}

    def by_name(raw: dict, name: str) -> dict | None:
        for r in raw.get("libs", []):
            if r.get("name") == name:
                return r
        return None

    def legacy_keys(page) -> dict:
        return page.evaluate(
            """() => ({
                draft: localStorage.getItem('mindcanvas.draft.v1'),
                autosave: localStorage.getItem('mindcanvas.autosave')
            })"""
        )

    def open_manager(page) -> None:
        page.locator('[data-act="file"]').click()
        page.wait_for_timeout(100)
        page.locator("#menu button", has_text="知识库管理…").click()
        page.wait_for_function("() => !document.getElementById('libModal').hidden", timeout=5000)
        page.wait_for_timeout(180)

    def manager_items(page) -> list[dict]:
        return page.evaluate(
            """() => [...document.querySelectorAll('#libList .lib-item')].map(it => ({
                id: it.dataset.libId,
                name: it.querySelector('.lib-name')?.textContent || '',
                active: it.classList.contains('active'),
                badge: it.querySelector('.lib-badge')?.textContent || '',
                meta: it.querySelector('.lib-meta')?.textContent || '',
                current: it.querySelector('.lib-main')?.getAttribute('aria-current') || '',
                deleteDisabled: !!it.querySelector('[data-lib-act=delete]')?.disabled,
                renameDisabled: !!it.querySelector('[data-lib-act=rename]')?.disabled
            }))"""
        )

    def click_lib_action(page, name: str, act: str) -> bool:
        return bool(page.evaluate(
            """([nm, act]) => {
                const it = [...document.querySelectorAll('#libList .lib-item')].find(x => (x.querySelector('.lib-name')?.textContent || '') === nm);
                const btn = it && it.querySelector('[data-lib-act="' + act + '"]');
                if (!btn) return false;
                btn.click();
                return true;
            }""",
            [name, act],
        ))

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

    def upload_file(page, name: str, text: str | None = None, mime: str = "application/json", path: Path | None = None) -> None:
        if path is not None:
            page.locator("#fileInput").set_input_files(str(path))
            return
        page.locator("#fileInput").set_input_files(
            {"name": name, "mimeType": mime, "buffer": (text or "").encode("utf-8")}
        )

    def wait_json_choice(page) -> None:
        page.wait_for_function("() => !document.getElementById('jsonImportModal').hidden", timeout=6000)
        page.wait_for_timeout(90)

    def import_json_new(page, fname: str, doc: dict) -> None:
        clear_toast(page)
        upload_file(page, fname, json.dumps(doc, ensure_ascii=False), "application/json")
        wait_json_choice(page)
        page.locator("#jsonImportOk").click()
        wait_toast(page, "已保存为新知识库", err=False)
        page.wait_for_timeout(240)

    def edit_node(page, node_id: str, new_text: str) -> None:
        page.evaluate("(id) => MindCanvas.select(id)", node_id)
        page.wait_for_timeout(160)
        page.keyboard.press("F2")
        page.wait_for_timeout(140)
        if not page.locator("#editor").is_visible():
            raise AssertionError("inline editor did not open for " + node_id)
        page.locator("#editor").fill(new_text)
        page.wait_for_timeout(70)
        page.keyboard.press("Enter")
        page.wait_for_timeout(260)

    def doc(page) -> dict:
        return page.evaluate("() => MindCanvas.getData()")

    def state(page) -> dict:
        return page.evaluate("() => MindCanvas.getState()")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)

            # ==================================================================
            # 1. IndexedDB baseline, manager UI, edit persistence, JSON imports
            # ==================================================================
            print("== 1. IndexedDB baseline, manager UI, edit persistence ==")
            ctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page = ctx.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(URL, wait_until="load")
            page.wait_for_timeout(1100)
            wait_boot(page)

            raw0 = raw_idb(page)
            check("IndexedDB database exposes libraries, meta and snapshots stores", sorted(raw0["stores"]) == ["libraries", "meta", "snapshots"], raw0["stores"])
            check("fresh boot creates exactly one library record", len(raw0["libs"]) == 1, len(raw0["libs"]))
            rec0 = raw0["libs"][0] if raw0["libs"] else {}
            check(
                "default library record has id, name, doc, timestamps and clean savedCore",
                isinstance(rec0.get("id"), str) and rec0["id"].startswith("lib-")
                and rec0.get("name") == DEFAULT_TITLE
                and rec0.get("doc", {}).get("format") == "mindcanvas"
                and rec0.get("doc", {}).get("root", {}).get("id") == "root"
                and isinstance(rec0.get("createdAt"), (int, float)) and rec0["createdAt"] > 0
                and isinstance(rec0.get("updatedAt"), (int, float)) and rec0["updatedAt"] >= rec0["createdAt"]
                and rec0.get("dirty") is False and isinstance(rec0.get("savedCore"), str) and len(rec0["savedCore"]) > 0
                and rec0["savedCore"] != LEGACY_SAVED,
                {k: rec0.get(k) for k in ("id", "name", "createdAt", "updatedAt", "dirty", "savedCore")},
            )
            check("meta.activeId points at the active library", raw0["activeId"] == rec0.get("id"), (raw0["activeId"], rec0.get("id")))
            lk = legacy_keys(page)
            check("IndexedDB mode writes no legacy autosave/draft keys", lk == {"draft": None, "autosave": None}, lk)

            # File menu entries for libraries
            page.locator('[data-act="file"]').click()
            page.wait_for_timeout(100)
            menu_labels = page.evaluate("() => [...document.querySelectorAll('#menu button span')].map(e => e.textContent)")
            check(
                "file menu exposes knowledge-base manager, new library and sample-to-new-library entries",
                "知识库管理…" in menu_labels and "新建知识库" in menu_labels and "载入内置示例到新知识库" in menu_labels,
                menu_labels,
            )
            page.locator("#menu button", has_text="知识库管理…").click()
            page.wait_for_function("() => !document.getElementById('libModal').hidden", timeout=5000)
            page.wait_for_timeout(180)
            items = manager_items(page)
            check("manager shows one active library with a current badge", len(items) == 1 and items[0]["name"] == DEFAULT_TITLE and items[0]["active"] and items[0]["badge"] == "当前" and items[0]["current"] == "true", items)
            check("last remaining library cannot be deleted", len(items) == 1 and items[0]["deleteDisabled"] is True and items[0]["renameDisabled"] is False, items)
            mgr_geom = page.evaluate(
                """() => {
                    const r = el => { const b = el.getBoundingClientRect(); return {x:b.x,y:b.y,w:b.width,h:b.height,right:b.right,bottom:b.bottom}; };
                    const card = document.querySelector('#libModal .lib-card');
                    const list = document.getElementById('libList');
                    return {card: r(card), list: r(list), vw: innerWidth, vh: innerHeight, overflowX: card.scrollWidth - card.clientWidth};
                }"""
            )
            check(
                "desktop manager card fits viewport without horizontal overflow",
                mgr_geom["card"]["x"] >= 0 and mgr_geom["card"]["y"] >= 0
                and mgr_geom["card"]["right"] <= mgr_geom["vw"] and mgr_geom["card"]["bottom"] <= mgr_geom["vh"]
                and mgr_geom["overflowX"] <= 0,
                mgr_geom,
            )
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)
            check("Escape closes the library manager", page.locator("#libModal").is_hidden())

            # Edit default library -> persists to IndexedDB as dirty, no legacy keys
            edit_node(page, "s1", "§1 概览：从监控到可观测性（P0 编辑）")
            st_edit = state(page)
            check("editing a node marks the active library dirty", st_edit["dirty"] is True, st_edit)
            flush(page)
            raw_edit = raw_idb(page)
            rec_edit = libs_by_id(raw_edit).get(rec0["id"], {})
            rec_edit_s1 = find_node(rec_edit.get("doc", {}), "s1") or {}
            check(
                "edit is persisted inside the same library record and updates updatedAt",
                len(raw_edit["libs"]) == 1 and rec_edit_s1.get("text") == "§1 概览：从监控到可观测性（P0 编辑）"
                and rec_edit.get("dirty") is True and rec_edit.get("updatedAt", 0) >= rec0["updatedAt"],
                (rec_edit_s1.get("text"), rec_edit.get("dirty")),
            )
            check("editing in IndexedDB mode still writes no legacy draft keys", legacy_keys(page) == {"draft": None, "autosave": None}, legacy_keys(page))
            page.keyboard.press("Control+z")
            page.wait_for_timeout(360)
            check("undo restores node and clean state", node_text(doc(page), "s1") == "§1 概览：从监控到可观测性" and state(page)["dirty"] is False, node_text(doc(page), "s1"))
            flush(page)
            raw_undo = raw_idb(page)
            rec_undo = libs_by_id(raw_undo).get(rec0["id"], {})
            check(
                "undo persistence updates dirty flag and content in IndexedDB",
                rec_undo.get("dirty") is False and (find_node(rec_undo.get("doc", {}), "s1") or {}).get("text") == "§1 概览：从监控到可观测性",
                (rec_undo.get("dirty"), (find_node(rec_undo.get("doc", {}), "s1") or {}).get("text")),
            )
            page.keyboard.press("Escape")
            page.wait_for_timeout(120)

            # ==================================================================
            # 2. JSON import protection: cancel, default new, replace confirm
            # ==================================================================
            print("== 2. JSON import choice, new-library default & replace confirmation ==")
            base_doc = canon(doc(page))
            base_raw = raw_idb(page)
            id0 = base_raw["activeId"]

            # 2a. cancel via button
            clear_toast(page)
            upload_file(page, "cancel-import.json", json.dumps({"meta": {"title": "取消导入测试"}, "root": {"id": "r", "text": "取消根", "children": []}}))
            wait_json_choice(page)
            choice = page.evaluate(
                """() => ({
                    title: document.getElementById('jsonImportTitle').textContent,
                    desc: document.getElementById('jsonImportDesc').textContent,
                    newChecked: document.getElementById('jsonImportNew').checked,
                    replaceChecked: document.getElementById('jsonImportReplace').checked,
                    newLabel: document.querySelector('label[for], .json-import-opt').textContent,
                    modalHidden: document.getElementById('modal').hidden
                })"""
            )
            check("JSON choice modal defaults to new library and does not show discard modal", choice["newChecked"] and not choice["replaceChecked"] and "cancel-import.json" in choice["desc"] and choice["modalHidden"], choice)
            page.locator("#jsonImportCancel").click()
            wait_toast(page, "已取消导入，当前知识库未修改", err=False)
            check(
                "cancelling JSON choice leaves current library, active id and library list unchanged",
                page.locator("#jsonImportModal").is_hidden() and canon(doc(page)) == base_doc
                and raw_idb(page)["activeId"] == id0 and len(raw_idb(page)["libs"]) == 1,
            )
            # 2b. cancel via Escape
            clear_toast(page)
            upload_file(page, "cancel-esc.json", json.dumps({"meta": {"title": "ESC 取消"}, "root": {"id": "r", "text": "ESC 根", "children": []}}))
            wait_json_choice(page)
            page.keyboard.press("Escape")
            wait_toast(page, "已取消导入，当前知识库未修改", err=False)
            check(
                "Escape cancels JSON choice without changing the current library",
                page.locator("#jsonImportModal").is_hidden() and canon(doc(page)) == base_doc and len(raw_idb(page)["libs"]) == 1,
            )

            # 2c. default new-library import
            new_json = {
                "format": "mindcanvas", "version": 1,
                "meta": {"title": "新知识库导入", "customMeta": "keep-json-meta"},
                "layout": "right",
                "root": {"id": "new-root", "text": "新知识库根", "children": [
                    {"id": "new-child", "text": "新子节点", "note": "新子备注", "customField": "keep-custom"}
                ]},
                "relations": [],
            }
            clear_toast(page)
            upload_file(page, "new-import.json", json.dumps(new_json, ensure_ascii=False), "application/json")
            wait_json_choice(page)
            check("new-library import closes the secondary discard modal", page.locator("#modal").is_hidden())
            page.locator("#jsonImportOk").click()
            t_new = wait_toast(page, "已打开 new-import.json · 已保存为新知识库", err=False)
            page.wait_for_timeout(260)
            raw_new = raw_idb(page)
            new_rec = raw_new["libs"] and next((r for r in raw_new["libs"] if r["id"] == raw_new["activeId"]), None)
            nd = doc(page)
            check(
                "JSON default import creates a separate clean library with data, meta and custom fields preserved",
                len(raw_new["libs"]) == 2 and new_rec and new_rec["id"] != id0 and new_rec["name"] == "新知识库导入"
                and new_rec["dirty"] is False and raw_new["activeId"] == new_rec["id"]
                and nd["meta"]["title"] == "新知识库导入" and nd["meta"].get("customMeta") == "keep-json-meta"
                and nd["layout"] == "right" and (find_node(nd, "new-child") or {}).get("customField") == "keep-custom"
                and (find_node(nd, "new-child") or {}).get("note") == "新子备注"
                and state(page)["dirty"] is False,
                {"rec": {k: new_rec.get(k) for k in ("id", "name", "dirty")} if new_rec else None, "active": raw_new["activeId"], "toast": t_new},
            )
            old_after_new = libs_by_id(raw_new).get(id0, {})
            check(
                "JSON new-library import leaves the previous library document, name and clean state untouched",
                old_after_new.get("name") == DEFAULT_TITLE and canon(old_after_new.get("doc")) == base_doc and old_after_new.get("dirty") is False,
            )
            check("new library import closes choice modal", page.locator("#jsonImportModal").is_hidden())

            # 2d. replace current library requires secondary confirmation; cancel/ESC preserve everything
            edit_node(page, "new-child", "新子节点（修改）")
            flush(page)
            dirty_before = canon(doc(page))
            id_new = new_rec["id"]
            name_new = new_rec["name"]
            replace_doc = {
                "format": "mindcanvas", "version": 1, "meta": {"title": "替换后的知识库"}, "layout": "mindmap",
                "root": {"id": "rep-root", "text": "替换根", "children": [{"id": "rep-child", "text": "替换子"}]},
                "relations": [],
            }
            clear_toast(page)
            upload_file(page, "replace-import.json", json.dumps(replace_doc, ensure_ascii=False), "application/json")
            wait_json_choice(page)
            page.locator("#jsonImportReplace").check()
            page.wait_for_timeout(80)
            page.locator("#jsonImportOk").click()
            page.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            sec = page.evaluate("() => ({title: document.getElementById('mTitle').textContent, inputHidden: document.getElementById('mInput').hidden})")
            check(
                "choosing replace opens a secondary confirmation and leaves current library untouched before confirm",
                "确认替换当前知识库" in sec["title"] and "无法撤销" in sec["title"] and sec["inputHidden"]
                and canon(doc(page)) == dirty_before and len(raw_idb(page)["libs"]) == 2 and not page.locator("#jsonImportModal").is_hidden(),
                sec,
            )
            page.locator("#mCancel").click()
            page.wait_for_timeout(160)
            check(
                "cancelling secondary replace confirmation keeps choice modal, current library and library list intact",
                page.locator("#modal").is_hidden() and not page.locator("#jsonImportModal").is_hidden()
                and canon(doc(page)) == dirty_before and len(raw_idb(page)["libs"]) == 2 and raw_idb(page)["activeId"] == id_new,
            )
            page.locator("#jsonImportOk").click()
            page.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_timeout(140)
            check(
                "Escape cancels secondary replace confirmation without modifying the current library",
                page.locator("#modal").is_hidden() and not page.locator("#jsonImportModal").is_hidden()
                and canon(doc(page)) == dirty_before and len(raw_idb(page)["libs"]) == 2,
            )
            # proceed with replace for real
            page.locator("#jsonImportOk").click()
            page.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            clear_toast(page)
            page.locator("#mOk").click()
            wait_toast(page, "已打开 replace-import.json · 已替换当前知识库", err=False)
            page.wait_for_timeout(280)
            raw_rep = raw_idb(page)
            rep_rec = libs_by_id(raw_rep).get(id_new, {})
            rd = doc(page)
            check(
                "confirmed JSON replace overwrites current library in place, keeping id/name and clearing dirty",
                len(raw_rep["libs"]) == 2 and raw_rep["activeId"] == id_new
                and rep_rec.get("name") == name_new and rep_rec.get("dirty") is False
                and rd["meta"]["title"] == "替换后的知识库" and rd["root"]["text"] == "替换根"
                and (find_node(rd, "rep-child") or {}).get("text") == "替换子"
                and state(page)["dirty"] is False
                and page.locator("#jsonImportModal").is_hidden(),
                {"rec": {k: rep_rec.get(k) for k in ("id", "name", "dirty")}, "title": rd["meta"]["title"]},
            )
            check("replace keeps other libraries untouched", canon(libs_by_id(raw_rep).get(id0, {}).get("doc")) == base_doc)

            # 2e. invalid JSON never opens choice and never changes current library
            before_bad = canon(doc(page))
            count_bad = len(raw_idb(page)["libs"])
            clear_toast(page)
            upload_file(page, "broken.json", "{not valid json", "application/json")
            wait_toast(page, "无法解析文件", err=True)
            page.wait_for_timeout(150)
            check(
                "invalid JSON shows error, opens no choice modal and leaves current library unchanged",
                page.locator("#jsonImportModal").is_hidden() and canon(doc(page)) == before_bad and len(raw_idb(page)["libs"]) == count_bad,
            )

            # ==================================================================
            # 3. Other import formats create new libraries without touching current
            # ==================================================================
            print("== 3. MD / TXT / OPML / XML / PDF / DOCX import protection ==")
            # Make current library dirty so we prove import creates a new library and preserves it
            edit_node(page, "rep-child", "替换子（未保存修改）")
            flush(page)
            cur_id = raw_idb(page)["activeId"]
            cur_doc = canon(doc(page))
            cur_rec = libs_by_id(raw_idb(page)).get(cur_id, {})
            check("current library is dirty before format imports", cur_rec.get("dirty") is True and state(page)["dirty"] is True)
            count_before_formats = len(raw_idb(page)["libs"])

            # Mark dialog observation for only the unexpected modal
            page.evaluate(
                """() => {
                    window.__p0SeenModal = false; window.__p0SeenImport = false;
                    for (const [id, key] of [['modal', '__p0SeenModal'], ['importModal', '__p0SeenImport']]) {
                        const el = document.getElementById(id);
                        new MutationObserver(() => { if (!el.hidden) window[key] = true; })
                            .observe(el, {attributes: true, attributeFilter: ['hidden']});
                    }
                }"""
            )

            # MD
            md_text = "# Markdown 根\n## 章节一\n- 条目 A\n- 条目 B\n## 章节二\n- 条目 C\n"
            clear_toast(page)
            upload_file(page, "outline.md", md_text, "text/markdown")
            wait_toast(page, "已打开 outline.md · 已保存为新知识库", err=False)
            page.wait_for_timeout(260)
            md_d = doc(page)
            md_raw = raw_idb(page)
            check(
                "Markdown import creates a new library and preserves dirty current library",
                len(md_raw["libs"]) == count_before_formats + 1 and md_raw["activeId"] != cur_id
                and md_d["root"]["text"] == "Markdown 根"
                and canon(libs_by_id(md_raw)[cur_id]["doc"]) == cur_doc
                and libs_by_id(md_raw)[cur_id]["dirty"] is True,
                (len(md_raw["libs"]), count_before_formats, md_raw["activeId"], cur_id),
            )
            prev_id, prev_doc, prev_count = raw_idb(page)["activeId"], canon(md_d), len(raw_idb(page)["libs"])

            # TXT
            txt_text = "- TXT 中心\n  - 子项一\n    - 孙项\n  - 子项二\n"
            clear_toast(page)
            upload_file(page, "outline.txt", txt_text, "text/plain")
            wait_toast(page, "已打开 outline.txt · 已保存为新知识库", err=False)
            page.wait_for_timeout(240)
            tx_d = doc(page)
            tx_raw = raw_idb(page)
            check(
                "TXT import creates a new library and preserves previous library",
                len(tx_raw["libs"]) == prev_count + 1 and tx_raw["activeId"] != prev_id
                and tx_d["root"]["text"] == "TXT 中心"
                and canon(libs_by_id(tx_raw)[prev_id]["doc"]) == prev_doc,
            )
            prev_id, prev_doc, prev_count = tx_raw["activeId"], canon(tx_d), len(tx_raw["libs"])

            # OPML
            opml_text = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0"><head><title>OPML 导入库</title></head><body>
<outline text="OPML 根"><outline text="OPML 子节点" _note="OPML 备注" url="https://example.com/opml"/></outline>
</body></opml>
"""
            clear_toast(page)
            upload_file(page, "library.opml", opml_text, "application/xml")
            wait_toast(page, "已打开 library.opml · 已保存为新知识库", err=False)
            page.wait_for_timeout(240)
            op_d = doc(page)
            op_raw = raw_idb(page)
            op_child = next((n for n in walk_nodes(op_d["root"]) if n.get("text") == "OPML 子节点"), None)
            check(
                "OPML import creates a new library with notes/links and preserves previous library",
                len(op_raw["libs"]) == prev_count + 1 and op_raw["activeId"] != prev_id
                and op_d["meta"]["title"] == "OPML 导入库" and op_d["root"]["text"] == "OPML 根"
                and op_child is not None and op_child.get("note") == "OPML 备注"
                and op_child.get("link") == "https://example.com/opml"
                and canon(libs_by_id(op_raw)[prev_id]["doc"]) == prev_doc,
                op_child,
            )
            prev_id, prev_doc, prev_count = op_raw["activeId"], canon(op_d), len(op_raw["libs"])

            # XML
            xml_text = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0"><head><title>XML 导入库</title></head><body>
<outline text="XML 根"><outline text="XML 子项"/></outline>
</body></opml>
"""
            clear_toast(page)
            upload_file(page, "library.xml", xml_text, "application/xml")
            wait_toast(page, "已打开 library.xml · 已保存为新知识库", err=False)
            page.wait_for_timeout(240)
            xm_d = doc(page)
            xm_raw = raw_idb(page)
            check(
                "XML import creates a new library and preserves previous library",
                len(xm_raw["libs"]) == prev_count + 1 and xm_raw["activeId"] != prev_id
                and xm_d["meta"]["title"] == "XML 导入库" and xm_d["root"]["text"] == "XML 根"
                and canon(libs_by_id(xm_raw)[prev_id]["doc"]) == prev_doc,
            )
            prev_id, prev_doc, prev_count = xm_raw["activeId"], canon(xm_d), len(xm_raw["libs"])

            # PDF: preview opens, confirm creates new library
            clear_toast(page)
            upload_file(page, "sample_document.pdf", path=FIX / "sample_document.pdf")
            page.wait_for_function("() => !document.getElementById('importModal').hidden", timeout=12000)
            page.wait_for_function("() => !document.getElementById('imConfirm').disabled", timeout=12000)
            check(
                "PDF preview leaves current library untouched before confirmation",
                canon(doc(page)) == prev_doc and len(raw_idb(page)["libs"]) == prev_count and raw_idb(page)["activeId"] == prev_id,
            )
            clear_toast(page)
            page.locator("#imConfirm").click()
            wait_toast(page, "已保存为新知识库", err=False, timeout=15000)
            page.wait_for_timeout(320)
            flush(page)
            pdf_raw = raw_idb(page)
            pdf_d = doc(page)
            check(
                "confirmed PDF import creates a new clean library and preserves the previous library",
                len(pdf_raw["libs"]) == prev_count + 1 and pdf_raw["activeId"] != prev_id
                and canon(libs_by_id(pdf_raw)[prev_id]["doc"]) == prev_doc
                and state(page)["dirty"] is False and len(list(walk_nodes(pdf_d["root"]))) >= 8
                and page.locator("#importModal").is_hidden(),
                (len(pdf_raw["libs"]), prev_count, pdf_raw["activeId"], prev_id, len(list(walk_nodes(pdf_d["root"])))),
            )
            prev_id, prev_doc, prev_count = pdf_raw["activeId"], canon(pdf_d), len(pdf_raw["libs"])

            # DOCX with dirty current library to verify it is flushed/preserved, not discarded
            pdf_root = doc(page)["root"]
            edit_node(page, pdf_root["id"], str(pdf_root.get("text", "根")) + "（已编辑）")
            flush(page)
            prev_doc = canon(doc(page))
            prev_id = raw_idb(page)["activeId"]
            prev_count = len(raw_idb(page)["libs"])
            clear_toast(page)
            upload_file(page, "sample_document.docx", path=FIX / "sample_document.docx")
            page.wait_for_function("() => !document.getElementById('importModal').hidden", timeout=12000)
            page.wait_for_function("() => !document.getElementById('imConfirm').disabled", timeout=12000)
            clear_toast(page)
            page.locator("#imConfirm").click()
            wait_toast(page, "已保存为新知识库", err=False, timeout=15000)
            page.wait_for_timeout(320)
            flush(page)
            docx_raw = raw_idb(page)
            docx_d = doc(page)
            check(
                "confirmed DOCX import creates a new clean library and keeps the previous dirty library intact",
                len(docx_raw["libs"]) == prev_count + 1 and docx_raw["activeId"] != prev_id
                and canon(libs_by_id(docx_raw)[prev_id]["doc"]) == prev_doc
                and libs_by_id(docx_raw)[prev_id]["dirty"] is True
                and state(page)["dirty"] is False and len(list(walk_nodes(docx_d["root"]))) == 14,
                (len(docx_raw["libs"]), prev_count, docx_raw["activeId"], prev_id, len(list(walk_nodes(docx_d["root"])))),
            )
            check(
                "format imports never opened the discard-confirm or JSON choice modal",
                page.evaluate("() => window.__p0SeenModal === false") and page.locator("#jsonImportModal").is_hidden(),
            )
            check("no legacy localStorage keys are created by any format import", legacy_keys(page) == {"draft": None, "autosave": None}, legacy_keys(page))

            # Folder import via the directory input creates a new library too
            prev_id = raw_idb(page)["activeId"]
            prev_doc = canon(doc(page))
            prev_count = len(raw_idb(page)["libs"])
            with tempfile.TemporaryDirectory() as td:
                folder_path = Path(td) / "P0Folder"
                folder_path.mkdir()
                (folder_path / "root.json").write_text(
                    json.dumps({"format": "mindcanvas", "version": 1, "meta": {"title": "文件夹导入库"}, "layout": "right",
                                "root": {"id": "fr", "text": "文件夹根", "children": [{"$ref": "child.json"}]}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                (folder_path / "child.json").write_text(
                    json.dumps({"id": "fc", "text": "文件夹子节点", "children": []}, ensure_ascii=False),
                    encoding="utf-8",
                )
                clear_toast(page)
                page.locator("#dirInput").set_input_files(str(folder_path))
                wait_toast(page, "已保存为新知识库", err=False)
                page.wait_for_timeout(300)
            flush(page)
            folder_raw = raw_idb(page)
            folder_d = doc(page)
            folder_child = next((n for n in walk_nodes(folder_d["root"]) if n.get("text") == "文件夹子节点"), None)
            check(
                "folder import creates a new library, merges referenced child JSON and preserves the current library",
                len(folder_raw["libs"]) == prev_count + 1 and folder_raw["activeId"] != prev_id
                and canon(libs_by_id(folder_raw)[prev_id]["doc"]) == prev_doc
                and folder_d["meta"]["title"] == "文件夹导入库"
                and folder_child is not None,
                {
                    "count": (len(folder_raw["libs"]), prev_count),
                    "active": (folder_raw["activeId"], prev_id),
                    "prev_same": canon(libs_by_id(folder_raw).get(prev_id, {}).get("doc")) == prev_doc,
                    "new_title": folder_d["meta"]["title"],
                    "root": folder_d["root"],
                },
            )
            check("desktop P0 main flow produced no page errors", len(errors) == 0, errors)
            ctx.close()

            # ==================================================================
            # 4. Library independence, undo/redo isolation, refresh, rename/delete
            # ==================================================================
            print("== 4. library independence, undo/redo isolation, refresh, rename/delete ==")
            ctx2 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            p2 = ctx2.new_page()
            errors2: list[str] = []
            p2.on("pageerror", lambda e: errors2.append(str(e)))
            p2.goto(URL, wait_until="load")
            p2.wait_for_timeout(1100)
            wait_boot(p2)
            base_raw2 = raw_idb(p2)
            base_id2 = base_raw2["activeId"]
            base_doc2 = canon(doc(p2))

            doc_a = {
                "meta": {"title": "知识库 A"}, "layout": "right",
                "root": {"id": "rootA", "text": "A 根", "children": [{"id": "childA", "text": "A 子", "note": "A 备注"}]},
                "relations": [],
            }
            import_json_new(p2, "lib-a.json", doc_a)
            raw_a = raw_idb(p2)
            rec_a = by_name(raw_a, "知识库 A")
            check("JSON import created library A alongside the default library", rec_a is not None and len(raw_a["libs"]) == 2 and raw_a["activeId"] == rec_a["id"], {"count": len(raw_a["libs"]), "active": raw_a["activeId"]})
            id_a = rec_a["id"]
            a_created = rec_a["createdAt"]

            # Two edits in A -> two independent history entries
            edit_node(p2, "childA", "A 子第一次修改")
            edit_node(p2, "childA", "A 子第二次修改")
            flush(p2)
            raw_a2 = raw_idb(p2)
            rec_a2 = libs_by_id(raw_a2)[id_a]
            check(
                "library A edits persist to its own record only",
                node_text(rec_a2["doc"], "childA") == "A 子第二次修改" and rec_a2["dirty"] is True
                and canon(libs_by_id(raw_a2)[base_id2]["doc"]) == base_doc2 and libs_by_id(raw_a2)[base_id2]["dirty"] is False
                and rec_a2["createdAt"] == a_created and rec_a2["updatedAt"] >= a_created,
                {"child": node_text(rec_a2["doc"], "childA"), "dirty": rec_a2["dirty"]},
            )

            # Create library B via manager button
            open_manager(p2)
            p2.locator("#libNew").click()
            wait_toast(p2, "已新建知识库", err=False)
            p2.wait_for_timeout(320)
            check("new library button creates library B and closes manager", p2.locator("#libModal").is_hidden())
            raw_b = raw_idb(p2)
            rec_b = by_name(raw_b, "中心主题")
            check(
                "new blank library B is stored as a third independent library",
                rec_b is not None and len(raw_b["libs"]) == 3 and raw_b["activeId"] == rec_b["id"]
                and canon(libs_by_id(raw_b)[id_a]["doc"]) and node_text(libs_by_id(raw_b)[id_a]["doc"], "childA") == "A 子第二次修改",
                {"count": len(raw_b["libs"]), "active": raw_b["activeId"]},
            )
            id_b = rec_b["id"]

            # Undo in fresh B does nothing and never touches A
            p2.keyboard.press("Control+z")
            p2.wait_for_timeout(260)
            raw_after_undo_b0 = raw_idb(p2)
            check(
                "Ctrl+Z in fresh library B does not undo edits from library A",
                doc(p2)["root"]["text"] == "中心主题" and node_text(libs_by_id(raw_after_undo_b0)[id_a]["doc"], "childA") == "A 子第二次修改",
            )

            # Edit B twice then undo/redo inside B
            b_root_id = doc(p2)["root"]["id"]
            edit_node(p2, b_root_id, "B 根一次")
            edit_node(p2, b_root_id, "B 根二次")
            check("editing library B produces dirty state", state(p2)["dirty"] is True)
            p2.keyboard.press("Control+z")
            p2.wait_for_timeout(340)
            check("undo in library B reverts only the latest B edit", doc(p2)["root"]["text"] == "B 根一次" and node_text(doc(p2), "childA") is None, doc(p2)["root"]["text"])
            p2.keyboard.press("Control+y")
            p2.wait_for_timeout(340)
            check("redo in library B restores B edit", doc(p2)["root"]["text"] == "B 根二次" and state(p2)["dirty"] is True, doc(p2)["root"]["text"])

            # Switch to A -> A's runtime history was captured; undo twice reaches original A child
            flush(p2)
            switch_to(p2, "知识库 A")
            check(
                "switching to library A restores its content and dirty state",
                doc(p2)["meta"]["title"] == "知识库 A" and node_text(doc(p2), "childA") == "A 子第二次修改" and state(p2)["dirty"] is True,
                (doc(p2)["meta"]["title"], node_text(doc(p2), "childA"), state(p2)["dirty"]),
            )
            raw_after_switch = raw_idb(p2)
            check("switching flushed library B content independently", node_text(libs_by_id(raw_after_switch)[id_b]["doc"], b_root_id) == "B 根二次" and raw_after_switch["activeId"] == id_a, node_text(libs_by_id(raw_after_switch)[id_b]["doc"], b_root_id))
            p2.keyboard.press("Control+z")
            p2.wait_for_timeout(320)
            check("first undo in A reverts A's second edit (history restored per library)", node_text(doc(p2), "childA") == "A 子第一次修改", node_text(doc(p2), "childA"))
            p2.keyboard.press("Control+z")
            p2.wait_for_timeout(320)
            check("second undo in A reverts A's first edit", node_text(doc(p2), "childA") == "A 子" and state(p2)["dirty"] is False, node_text(doc(p2), "childA"))
            p2.keyboard.press("Control+y")
            p2.wait_for_timeout(320)
            check("redo in A reapplies A's first edit only", node_text(doc(p2), "childA") == "A 子第一次修改" and state(p2)["dirty"] is True)
            flush(p2)
            raw_undo_a = raw_idb(p2)
            check(
                "undo/redo in A never touched library B or default library",
                node_text(libs_by_id(raw_undo_a)[id_b]["doc"], b_root_id) == "B 根二次"
                and canon(libs_by_id(raw_undo_a)[base_id2]["doc"]) == base_doc2,
            )

            # Switch back to B -> B history restored (undo once -> B 根一次)
            switch_to(p2, "中心主题")
            check("switching to B restores B doc and dirty state", doc(p2)["root"]["text"] == "B 根二次" and state(p2)["dirty"] is True)
            p2.keyboard.press("Control+z")
            p2.wait_for_timeout(320)
            check("B's own undo history is intact after switching back", doc(p2)["root"]["text"] == "B 根一次", doc(p2)["root"]["text"])
            p2.keyboard.press("Control+y")
            p2.wait_for_timeout(320)
            check("B redo returns to B 根二次", doc(p2)["root"]["text"] == "B 根二次")

            # Refresh restoration: active B restored with dirty content; undo history resets
            flush(p2)
            pre_reload = raw_idb(p2)
            pre_reload_active_doc = canon(doc(p2))
            p2.reload(wait_until="load")
            p2.wait_for_timeout(1000)
            wait_boot(p2)
            post_reload = raw_idb(p2)
            check(
                "refresh restores the active library id, name, dirty content and full library list",
                post_reload["activeId"] == id_b and len(post_reload["libs"]) == 3
                and doc(p2)["root"]["text"] == "B 根二次" and state(p2)["dirty"] is True
                and canon(doc(p2)) == pre_reload_active_doc
                and node_text(libs_by_id(post_reload)[id_a]["doc"], "childA") == "A 子第一次修改",
                {"active": post_reload["activeId"], "id_b": id_b, "count": len(post_reload["libs"]), "root": doc(p2)["root"]["text"], "dirty": state(p2)["dirty"]},
            )
            check("all records keep independent ids and timestamps after reload", len({r["id"] for r in post_reload["libs"]}) == 3 and all(isinstance(r.get("createdAt"), (int, float)) and isinstance(r.get("updatedAt"), (int, float)) for r in post_reload["libs"]))
            p2.keyboard.press("Control+z")
            p2.wait_for_timeout(280)
            check("fresh reload resets per-library undo history", doc(p2)["root"]["text"] == "B 根二次", doc(p2)["root"]["text"])

            # Rename inactive A -> library name changes, doc title unchanged
            open_manager(p2)
            check("manager lists all three libraries", len(manager_items(p2)) == 3, manager_items(p2))
            check("manager marks B active", any(it["name"] == "中心主题" and it["active"] for it in manager_items(p2)))
            clicked = click_lib_action(p2, "知识库 A", "rename")
            p2.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            ren = p2.evaluate("() => ({title: document.getElementById('mTitle').textContent, val: document.getElementById('mInput').value, hidden: document.getElementById('mInput').hidden})")
            check("rename library dialog prefills current library name", clicked and ren["title"] == "重命名知识库" and ren["val"] == "知识库 A" and ren["hidden"] is False, ren)
            p2.locator("#mInput").fill("项目 A（重命名）")
            clear_toast(p2)
            p2.locator("#mOk").click()
            wait_toast(p2, "已重命名为：项目 A（重命名）", err=False)
            p2.wait_for_timeout(260)
            flush(p2)
            raw_ren = raw_idb(p2)
            rec_ren = libs_by_id(raw_ren)[id_a]
            check(
                "renaming stores library name without changing document title or other libraries",
                rec_ren["name"] == "项目 A（重命名）" and rec_ren["doc"]["meta"]["title"] == "知识库 A"
                and libs_by_id(raw_ren)[id_b]["name"] == "中心主题"
                and any(it["name"] == "项目 A（重命名）" for it in manager_items(p2)),
                (rec_ren["name"], rec_ren["doc"]["meta"]["title"], [it["name"] for it in manager_items(p2)]),
            )
            # Switch to renamed A and rename active library
            switch_to(p2, "项目 A（重命名）")
            check("switching to renamed A restores A content and toast context", doc(p2)["meta"]["title"] == "知识库 A" and node_text(doc(p2), "childA") == "A 子第一次修改")
            open_manager(p2)
            click_lib_action(p2, "项目 A（重命名）", "rename")
            p2.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            p2.locator("#mInput").fill("项目 A（当前重命名）")
            clear_toast(p2)
            p2.locator("#mOk").click()
            wait_toast(p2, "已重命名为：项目 A（当前重命名）", err=False)
            p2.wait_for_timeout(260)
            flush(p2)
            raw_ren2 = raw_idb(p2)
            check(
                "renaming the active library persists its new name while keeping doc data and id",
                libs_by_id(raw_ren2)[id_a]["name"] == "项目 A（当前重命名）"
                and libs_by_id(raw_ren2)[id_a]["id"] == id_a
                and libs_by_id(raw_ren2)[id_a]["doc"]["meta"]["title"] == "知识库 A"
                and raw_ren2["activeId"] == id_a,
                libs_by_id(raw_ren2)[id_a]["name"],
            )

            # Switch to B, delete default library (cancel then confirm), then delete active B
            switch_to(p2, "中心主题")
            open_manager(p2)
            click_lib_action(p2, DEFAULT_TITLE, "delete")
            p2.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            del_dialog = p2.evaluate("() => document.getElementById('mTitle').textContent")
            check("delete library asks for confirmation", "确定删除知识库" in del_dialog and "删除后无法恢复" in del_dialog, del_dialog)
            p2.locator("#mCancel").click()
            p2.wait_for_timeout(150)
            check("cancelling delete keeps the library", len(raw_idb(p2)["libs"]) == 3 and len(manager_items(p2)) == 3)
            click_lib_action(p2, DEFAULT_TITLE, "delete")
            p2.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            clear_toast(p2)
            p2.locator("#mOk").click()
            wait_toast(p2, "已删除知识库", err=False)
            p2.wait_for_timeout(300)
            raw_del = raw_idb(p2)
            check(
                "deleting an inactive library removes only that library",
                len(raw_del["libs"]) == 2 and base_id2 not in libs_by_id(raw_del)
                and raw_del["activeId"] == id_b and doc(p2)["root"]["text"] == "B 根二次",
            )
            # Delete active B -> automatically switches to remaining A before deleting
            click_lib_action(p2, "中心主题", "delete")
            p2.wait_for_function("() => !document.getElementById('modal').hidden", timeout=5000)
            clear_toast(p2)
            p2.locator("#mOk").click()
            wait_toast(p2, "已删除知识库", err=False)
            p2.wait_for_timeout(340)
            raw_del2 = raw_idb(p2)
            check(
                "deleting the active library switches to another library before removing it",
                len(raw_del2["libs"]) == 1 and raw_del2["activeId"] == id_a and id_b not in libs_by_id(raw_del2)
                and doc(p2)["meta"]["title"] == "知识库 A" and node_text(doc(p2), "childA") == "A 子第一次修改",
                {"libs": [r["name"] for r in raw_del2["libs"]], "active": raw_del2["activeId"], "title": doc(p2)["meta"]["title"]},
            )
            p2.wait_for_timeout(180)
            if p2.locator("#libModal").is_hidden():
                open_manager(p2)
            last_items = manager_items(p2)
            check(
                "last remaining library cannot be deleted",
                len(last_items) == 1 and last_items[0]["name"] == "项目 A（当前重命名）" and last_items[0]["deleteDisabled"] is True and last_items[0]["active"] is True,
                last_items,
            )
            p2.keyboard.press("Escape")
            check("isolation flow produced no page errors", len(errors2) == 0, errors2)
            ctx2.close()

            # ==================================================================
            # 5. Legacy migration (draft + autosave), cleanup only after success
            # ==================================================================
            print("== 5. legacy autosave/draft migration ==")
            ts = 1700000000123
            draft_doc = {
                "format": "mindcanvas", "version": 1, "meta": {"title": "旧草稿：迁移测试", "draftMeta": "keep"},
                "layout": "right",
                "root": {"id": "legacy-draft-root", "text": "旧草稿根", "note": "草稿根备注", "children": [
                    {"id": "draft-child", "text": "草稿子节点", "note": "草稿子备注"}
                ]},
                "relations": [],
            }
            auto_doc = {
                "format": "mindcanvas", "version": 1, "meta": {"title": "旧自动保存：迁移测试"},
                "layout": "mindmap",
                "root": {"id": "legacy-auto-root", "text": "自动保存根", "children": [
                    {"id": "auto-child", "text": "自动保存子节点"}
                ]},
                "relations": [],
            }
            seed_script = """
            (() => {
                try {
                    if (!sessionStorage.getItem('__p0_seed_done')) {
                        sessionStorage.setItem('__p0_seed_done', '1');
                        localStorage.setItem('mindcanvas.draft.v1', JSON.stringify(%s));
                        localStorage.setItem('mindcanvas.autosave', JSON.stringify(%s));
                    }
                } catch (e) { window.__seedError = String(e); }
            })();
            """ % (
                json.dumps({"v": 1, "ts": ts, "title": "旧草稿：迁移测试", "data": draft_doc}, ensure_ascii=False),
                json.dumps(auto_doc, ensure_ascii=False),
            )
            ctx3 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            p3 = ctx3.new_page()
            errors3: list[str] = []
            p3.on("pageerror", lambda e: errors3.append(str(e)))
            p3.add_init_script(script=seed_script)
            p3.goto(URL, wait_until="load")
            p3.wait_for_timeout(1200)
            wait_boot(p3)
            p3.wait_for_timeout(200)
            raw_mig = raw_idb(p3)
            migrated = [r for r in raw_mig["libs"] if r.get("savedCore") == LEGACY_SAVED]
            default_mig = [r for r in raw_mig["libs"] if r.get("savedCore") != LEGACY_SAVED]
            draft_rec = next((r for r in migrated if r["doc"]["root"]["id"] == "legacy-draft-root"), None)
            auto_rec = next((r for r in migrated if r["doc"]["root"]["id"] == "legacy-auto-root"), None)
            check(
                "migration creates the default library plus dirty draft and autosave libraries",
                len(raw_mig["libs"]) == 3 and len(default_mig) == 1 and default_mig[0]["dirty"] is False
                and draft_rec is not None and auto_rec is not None,
                {"count": len(raw_mig["libs"]), "ids": [r["doc"]["root"]["id"] for r in raw_mig["libs"]]},
            )
            check(
                "migrated libraries preserve doc content, metadata, dirty flag and legacy savedCore marker",
                draft_rec and auto_rec
                and draft_rec["name"] == "旧草稿：迁移测试" and draft_rec["dirty"] is True and draft_rec["doc"]["meta"].get("draftMeta") == "keep"
                and node_text(draft_rec["doc"], "draft-child") == "草稿子节点"
                and auto_rec["name"] == "旧自动保存：迁移测试" and auto_rec["dirty"] is True
                and node_text(auto_rec["doc"], "auto-child") == "自动保存子节点"
                and draft_rec["createdAt"] == ts and draft_rec["updatedAt"] >= ts,
                {"draft": draft_rec and {k: draft_rec.get(k) for k in ("name", "dirty", "createdAt", "savedCore")}, "auto": auto_rec and {k: auto_rec.get(k) for k in ("name", "dirty", "savedCore")}},
            )
            check(
                "migrated legacy draft is preferred as the active library and shown dirty",
                raw_mig["activeId"] == (draft_rec or {}).get("id") and doc(p3)["meta"]["title"] == "旧草稿：迁移测试"
                and node_text(doc(p3), "draft-child") == "草稿子节点" and state(p3)["dirty"] is True,
                {"active": raw_mig["activeId"], "draftId": (draft_rec or {}).get("id"), "title": doc(p3)["meta"]["title"]},
            )
            check(
                "legacy localStorage keys are removed only after successful migration write",
                legacy_keys(p3) == {"draft": None, "autosave": None},
                legacy_keys(p3),
            )
            p3.wait_for_timeout(200)
            check("migration suppresses legacy draft recovery bar after legacy keys are removed", p3.locator("#recover").is_hidden())

            # Refresh restores migrated active draft; no re-migration
            active_draft_id = raw_mig["activeId"]
            p3.reload(wait_until="load")
            p3.wait_for_timeout(1100)
            wait_boot(p3)
            raw_mig2 = raw_idb(p3)
            check(
                "refresh restores the migrated draft library with dirty state and no duplicate libraries",
                len(raw_mig2["libs"]) == 3 and raw_mig2["activeId"] == active_draft_id
                and doc(p3)["meta"]["title"] == "旧草稿：迁移测试" and state(p3)["dirty"] is True
                and legacy_keys(p3) == {"draft": None, "autosave": None} and p3.locator("#recover").is_hidden(),
                {"count": len(raw_mig2["libs"]), "active": raw_mig2["activeId"], "title": doc(p3)["meta"]["title"], "dirty": state(p3)["dirty"]},
            )
            # Switch to migrated autosave library and verify it is usable
            auto_name = (auto_rec or {}).get("name", "旧自动保存：迁移测试")
            switch_to(p3, auto_name)
            check(
                "migrated autosave library can be switched to and remains dirty with its own content",
                doc(p3)["meta"]["title"] == "旧自动保存：迁移测试" and node_text(doc(p3), "auto-child") == "自动保存子节点"
                and state(p3)["dirty"] is True,
                (doc(p3)["meta"]["title"], state(p3)["dirty"]),
            )
            check("migration flow produced no page errors", len(errors3) == 0, errors3)
            ctx3.close()

            # ==================================================================
            # 6. Fallback (IndexedDB unavailable) keeps legacy keys & recovery
            # ==================================================================
            print("== 6. IndexedDB fallback keeps legacy keys and draft recovery ==")
            fallback_seed = seed_script + """
            (() => { try { Object.defineProperty(window, 'indexedDB', {value: undefined, configurable: true}); } catch {} })();
            """
            ctx4 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            p4 = ctx4.new_page()
            errors4: list[str] = []
            p4.on("pageerror", lambda e: errors4.append(str(e)))
            p4.add_init_script(script=fallback_seed)
            p4.goto(URL, wait_until="load")
            p4.wait_for_timeout(1200)
            wait_boot(p4)
            p4.wait_for_timeout(220)
            fb = p4.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1') || 'null')")
            lk4 = legacy_keys(p4)
            check(
                "fallback mode stores libraries in localStorage without clearing legacy keys",
                fb is not None and len(fb.get("libs", [])) == 1 and fb.get("activeId") == fb["libs"][0]["id"]
                and lk4["draft"] is not None and lk4["autosave"] is not None,
                {"fb": fb and len(fb.get("libs", [])), "keys": {k: bool(v) for k, v in lk4.items()}},
            )
            check(
                "fallback mode still offers legacy draft recovery because keys were not migrated",
                not p4.locator("#recover").is_hidden() and "旧草稿：迁移测试" in (p4.locator("#recoverText").text_content() or ""),
                p4.locator("#recoverText").text_content(),
            )
            p4.locator("#recoverRestore").click()
            p4.wait_for_timeout(280)
            check(
                "fallback draft recovery restores the legacy draft as an unsaved document",
                doc(p4)["meta"]["title"] == "旧草稿：迁移测试" and node_text(doc(p4), "draft-child") == "草稿子节点"
                and state(p4)["dirty"] is True and p4.locator("#recover").is_hidden(),
            )
            check("fallback recovery keeps legacy keys for compatibility", legacy_keys(p4)["draft"] is not None and legacy_keys(p4)["autosave"] is not None)
            # Create a second fallback library, verify independent storage/switch
            open_manager(p4)
            p4.locator("#libNew").click()
            wait_toast(p4, "已新建知识库", err=False)
            p4.wait_for_timeout(360)
            fb2 = p4.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.libraries.fallback.v1') || 'null')")
            check("fallback mode supports multiple libraries", fb2 is not None and len(fb2.get("libs", [])) == 2 and fb2.get("activeId") != fb.get("activeId"), fb2 and len(fb2.get("libs", [])))
            # switch back to recovered draft library in fallback store via manager
            draft_lib_name = next((r.get("name") for r in fb2.get("libs", []) if r.get("doc", {}).get("root", {}).get("id") == "legacy-draft-root"), None)
            if draft_lib_name:
                switch_to(p4, draft_lib_name)
                check(
                    "fallback libraries switch back independently",
                    doc(p4)["meta"]["title"] == "旧草稿：迁移测试" and node_text(doc(p4), "draft-child") == "草稿子节点",
                    {"name": draft_lib_name, "title": doc(p4)["meta"]["title"]},
                )
            else:
                check("fallback migrated active record persisted", False, fb2)
            check("fallback flow produced no page errors", len(errors4) == 0, errors4)
            ctx4.close()

            # ==================================================================
            # 7. Migration write failure must NOT clear legacy keys
            # ==================================================================
            print("== 7. migration write failure preserves legacy data ==")
            fail_seed = seed_script + """
            (() => {
                try {
                    const orig = IDBDatabase.prototype.transaction;
                    IDBDatabase.prototype.transaction = function(stores, mode, ...rest) {
                        if (mode === 'readwrite') throw new Error('simulated IndexedDB write failure');
                        return orig.call(this, stores, mode, ...rest);
                    };
                } catch (e) { window.__txPatchError = String(e); }
            })();
            """
            ctx5 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            p5 = ctx5.new_page()
            errors5: list[str] = []
            p5.on("pageerror", lambda e: errors5.append(str(e)))
            p5.add_init_script(script=fail_seed)
            p5.goto(URL, wait_until="load")
            p5.wait_for_timeout(1200)
            wait_boot(p5)
            p5.wait_for_timeout(220)
            raw_fail = raw_idb(p5)
            lk5 = legacy_keys(p5)
            check(
                "failed migration write leaves IndexedDB empty and legacy keys intact",
                len(raw_fail["libs"]) == 0 and lk5["draft"] is not None and lk5["autosave"] is not None,
                {"libs": len(raw_fail["libs"]), "keys": {k: bool(v) for k, v in lk5.items()}, "patchError": p5.evaluate("() => window.__txPatchError || ''")},
            )
            recover_shown = not p5.locator("#recover").is_hidden() and "旧草稿：迁移测试" in (p5.locator("#recoverText").text_content() or "")
            recover_text = p5.locator("#recoverText").text_content()
            if recover_shown:
                p5.locator("#recoverRestore").click()
                p5.wait_for_timeout(260)
            check(
                "failed migration keeps legacy draft recoverable via the recovery bar or already loaded in memory",
                recover_shown or (doc(p5)["meta"]["title"] == "旧草稿：迁移测试" and legacy_keys(p5)["draft"] is not None),
                {"recoverShown": recover_shown, "recoverText": recover_text, "title": doc(p5)["meta"]["title"]},
            )
            check(
                "legacy draft after failed migration is loaded in memory and keeps legacy keys",
                doc(p5)["meta"]["title"] == "旧草稿：迁移测试" and node_text(doc(p5), "draft-child") == "草稿子节点"
                and state(p5)["dirty"] is True and legacy_keys(p5)["draft"] is not None and legacy_keys(p5)["autosave"] is not None,
                {"title": doc(p5)["meta"]["title"], "dirty": state(p5)["dirty"]},
            )
            check("failed-migration flow produced no page errors", len(errors5) == 0, errors5)
            ctx5.close()

            # ==================================================================
            # 8. Copilot context & state isolation across library switches
            # ==================================================================
            print("== 8. Copilot context/reset isolation across library switches ==")
            server, server_state = start_mock_server()
            port = server.server_port
            try:
                ctx6 = browser.new_context(viewport={"width": 1400, "height": 900}, offline=False)
                p6 = ctx6.new_page()
                errors6: list[str] = []
                p6.on("pageerror", lambda e: errors6.append(str(e)))
                p6.goto(URL, wait_until="load")
                p6.wait_for_timeout(1100)
                wait_boot(p6)
                # Configure via persisted UI storage (same shape as settings UI) then reload
                p6.evaluate(
                    """({base, key}) => {
                        localStorage.setItem('mindcanvas.copilot.config', JSON.stringify({baseUrl: base, model: 'mock-model'}));
                        sessionStorage.setItem('mindcanvas.copilot.key', key);
                    }""",
                    {"base": f"http://127.0.0.1:{port}/v1", "key": COPILOT_SECRET},
                )
                p6.reload(wait_until="load")
                p6.wait_for_timeout(1000)
                wait_boot(p6)

                lib_alpha = {
                    "meta": {"title": "甲库 Alpha"}, "layout": "right",
                    "root": {"id": "alpha-root", "text": "甲库独有根 ALPHA_ONLY_ROOT", "note": "甲库根笔记 ALPHA_NOTE", "children": [
                        {"id": "alpha-a", "text": "甲库节点一 ALPHA_ONE", "note": "甲库笔记一 ALPHA_ONLY_A"},
                        {"id": "alpha-b", "text": "甲库节点二 ALPHA_TWO", "note": "甲库笔记二"},
                    ]},
                    "relations": [],
                }
                lib_beta = {
                    "meta": {"title": "乙库 Beta"}, "layout": "right",
                    "root": {"id": "beta-root", "text": "乙库独有根 BETA_ONLY_ROOT", "note": "乙库根笔记 BETA_NOTE", "children": [
                        {"id": "beta-a", "text": "乙库节点一 BETA_ONE", "note": "乙库笔记一 BETA_ONLY_A"},
                        {"id": "beta-b", "text": "乙库节点二 BETA_TWO", "note": "乙库笔记二 BETA_NOTE_B"},
                        {"id": "beta-c", "text": "乙库节点三 BETA_THREE", "note": "乙库笔记三"},
                        {"id": "beta-d", "text": "乙库节点四 BETA_FOUR", "note": "乙库笔记四"},
                    ]},
                    "relations": [],
                }
                import_json_new(p6, "alpha.json", lib_alpha)
                import_json_new(p6, "beta.json", lib_beta)
                raw6_0 = raw_idb(p6)
                alpha_rec = by_name(raw6_0, "甲库 Alpha")
                beta_rec = by_name(raw6_0, "乙库 Beta")
                check("Copilot test libraries alpha/beta created independently", alpha_rec is not None and beta_rec is not None and raw6_0["activeId"] == beta_rec["id"] and len(raw6_0["libs"]) == 3)

                # Open Copilot panel; B beta is active
                if p6.locator("#copilotPanel").is_hidden():
                    p6.locator("#copilotOrb").click()
                    p6.wait_for_timeout(220)
                panel_before = p6.evaluate(
                    """() => ({
                        hidden: document.getElementById('copilotPanel').hidden,
                        summary: document.getElementById('cpCtxSummary').innerText,
                        footer: document.querySelector('.cp-compose-foot').innerText,
                        label: document.querySelector('#cpContextBar small').innerText,
                        emptyText: document.getElementById('cpEmptyText').innerText,
                        model: document.getElementById('cpModelLabel').textContent
                    })"""
                )
                check(
                    "Copilot panel reads current library B context and keeps read-only labels",
                    panel_before["hidden"] is False and "5 节点" in panel_before["summary"]
                    and "只读" in panel_before["label"] and "只读上下文" in panel_before["footer"] and "不修改导图" in panel_before["footer"]
                    and "不会修改导图" in panel_before["emptyText"] and "mock-model" in panel_before["model"],
                    panel_before,
                )

                def send_cp(text: str) -> None:
                    p6.locator("#cpInput").fill(text)
                    p6.locator("#cpInput").press("Enter")

                def cp_msgs(page) -> list[dict]:
                    return page.evaluate(
                        """() => [...document.querySelectorAll('#cpMessages .cp-msg')].map(r => ({
                            role: r.classList.contains('user') ? 'user' : 'assistant',
                            error: r.classList.contains('error'),
                            text: (r.querySelector('.cp-bubble')?.innerText || '')
                        }))"""
                    )

                # Chat in B
                send_cp("请总结乙库内容")
                p6.wait_for_function("() => document.querySelectorAll('#cpMessages .cp-msg').length === 2 && document.getElementById('cpStop').hidden", timeout=15000)
                p6.wait_for_timeout(120)
                posts = server_state["posts"]
                check("Copilot request sent to configured Chat Completions endpoint", len(posts) == 1 and posts[0]["path"].endswith("/chat/completions") and posts[0]["authorization"] == "Bearer " + COPILOT_SECRET, [(x["path"], x["authorization"][:12]) for x in posts])
                sys_b = posts[0]["body"]["messages"][0]["content"] if posts and posts[0]["body"] else ""
                check(
                    "Copilot system context uses active library B only (no alpha content/ids)",
                    "乙库独有根 BETA_ONLY_ROOT" in sys_b and "BETA_ONLY_A" in sys_b and "id=beta-root" in sys_b and "id=beta-a" in sys_b
                    and "甲库独有根" not in sys_b and "ALPHA_ONLY" not in sys_b and "id=alpha-root" not in sys_b and "id=alpha-a" not in sys_b,
                    sys_b[:400],
                )
                msgs_b = cp_msgs(p6)
                check("Copilot renders B chat turn with streamed reply", len(msgs_b) == 2 and msgs_b[0]["role"] == "user" and msgs_b[1]["role"] == "assistant" and "当前知识库回答-1" in msgs_b[1]["text"], msgs_b)

                # Switch B -> A via manager: chat must reset, panel stays open, config/key kept
                open_manager(p6)
                switch_to(p6, "甲库 Alpha")
                p6.wait_for_timeout(260)
                after_switch = p6.evaluate(
                    """() => ({
                        panelHidden: document.getElementById('copilotPanel').hidden,
                        msgCount: document.querySelectorAll('#cpMessages .cp-msg').length,
                        emptyHidden: document.getElementById('cpEmpty').hidden,
                        summary: document.getElementById('cpCtxSummary').innerText,
                        footer: document.querySelector('.cp-compose-foot').innerText,
                        stopHidden: document.getElementById('cpStop').hidden,
                        orbState: document.getElementById('copilotOrb').dataset.state,
                        model: document.getElementById('cpModelLabel').textContent,
                        cfg: localStorage.getItem('mindcanvas.copilot.config'),
                        key: sessionStorage.getItem('mindcanvas.copilot.key')
                    })"""
                )
                check(
                    "switching libraries clears Copilot messages/context and resets Orb while keeping panel open",
                    after_switch["panelHidden"] is False and after_switch["msgCount"] == 0 and after_switch["emptyHidden"] is False
                    and "3 节点" in after_switch["summary"] and after_switch["stopHidden"] is True and after_switch["orbState"] == "idle"
                    and "只读上下文" in after_switch["footer"],
                    after_switch,
                )
                check(
                    "switching libraries keeps model configuration and session-only API key",
                    "mock-model" in after_switch["model"] and "mock-model" in (after_switch["cfg"] or "")
                    and after_switch["key"] == COPILOT_SECRET,
                    {k: after_switch[k] for k in ("model", "cfg")},
                )

                # Chat in A -> request context must use A only
                send_cp("请总结甲库内容")
                p6.wait_for_function("() => document.querySelectorAll('#cpMessages .cp-msg').length === 2 && document.getElementById('cpStop').hidden", timeout=15000)
                p6.wait_for_timeout(120)
                posts2 = [x for x in server_state["posts"] if x.get("body")]
                sys_a = posts2[-1]["body"]["messages"][0]["content"]
                check(
                    "after switching, Copilot sends the new library A context and not B",
                    len(posts2) == 2 and "甲库独有根 ALPHA_ONLY_ROOT" in sys_a and "ALPHA_ONLY_A" in sys_a
                    and "id=alpha-root" in sys_a and "id=alpha-a" in sys_a
                    and "乙库独有根" not in sys_a and "BETA_ONLY" not in sys_a and "id=beta-root" not in sys_a and "id=beta-a" not in sys_a,
                    sys_a[:400],
                )
                msgs_a = cp_msgs(p6)
                check("Copilot renders A chat turn after reset", len(msgs_a) == 2 and "当前知识库回答-2" in msgs_a[1]["text"], msgs_a)

                # In-flight slow stream: switch mid-stream and verify no cross-library leak
                switch_to(p6, "乙库 Beta")
                p6.wait_for_timeout(200)
                send_cp("SLOW 请慢慢回答乙库")
                p6.wait_for_function("() => !document.getElementById('cpStop').hidden", timeout=8000)
                p6.wait_for_timeout(180)
                partial = cp_msgs(p6)
                check("slow stream is in flight and shows partial text in B", any("慢速片段一" in m["text"] for m in partial), partial)
                open_manager(p6)
                switch_to(p6, "甲库 Alpha")
                p6.wait_for_timeout(220)
                reset_mid = p6.evaluate(
                    """() => ({
                        msgCount: document.querySelectorAll('#cpMessages .cp-msg').length,
                        msgsText: document.getElementById('cpMessages').innerText,
                        stopHidden: document.getElementById('cpStop').hidden,
                        orbState: document.getElementById('copilotOrb').dataset.state,
                        summary: document.getElementById('cpCtxSummary').innerText,
                        inputDisabled: document.getElementById('cpInput').disabled
                    })"""
                )
                check(
                    "switching libraries during streaming aborts the old stream and clears its partial reply",
                    reset_mid["msgCount"] == 0 and "慢速片段" not in reset_mid["msgsText"]
                    and reset_mid["stopHidden"] is True and reset_mid["orbState"] == "idle" and "3 节点" in reset_mid["summary"]
                    and not reset_mid["inputDisabled"],
                    reset_mid,
                )
                # wait for slow server response to finish; nothing may leak into A
                p6.wait_for_timeout(1500)
                post_slow = p6.evaluate(
                    """() => ({
                        msgCount: document.querySelectorAll('#cpMessages .cp-msg').length,
                        msgsText: document.getElementById('cpMessages').innerText,
                        orbState: document.getElementById('copilotOrb').dataset.state,
                        stopHidden: document.getElementById('cpStop').hidden,
                        activeTitle: MindCanvas.getData().meta.title
                    })"""
                )
                check(
                    "late chunks from the aborted B stream never appear in library A",
                    post_slow["msgCount"] == 0 and "慢速片段" not in post_slow["msgsText"] and "当前知识库回答" not in post_slow["msgsText"]
                    and post_slow["orbState"] == "idle" and post_slow["stopHidden"] is True
                    and post_slow["activeTitle"] == "甲库 Alpha",
                    post_slow,
                )

                # Secret safety after all switches and data in each library is independent
                safety = p6.evaluate(
                    """({secret}) => {
                        const ls = Object.fromEntries(Object.keys(localStorage).map(k => [k, localStorage.getItem(k)]));
                        const all = JSON.stringify(MindCanvas.getData()) + MindCanvas.exportHTML() + MindCanvas.exportSVG() + MindCanvas.toMarkdown() + MindCanvas.toMarkdownFull() + MindCanvas.toOpml();
                        const dom = document.getElementById('copilotPanel').innerHTML + document.getElementById('svg').innerHTML;
                        return {
                            inLS: JSON.stringify(ls).includes(secret),
                            inDataExports: all.includes(secret),
                            inDom: dom.includes(secret),
                            inLocalStorageText: JSON.stringify(ls).includes(secret),
                            keySession: sessionStorage.getItem('mindcanvas.copilot.key') === secret,
                            title: MindCanvas.getData().meta.title
                        };
                    }""",
                    {"secret": COPILOT_SECRET},
                )
                check(
                    "Copilot key stays session-only and never enters libraries, exports, DOM or localStorage",
                    not safety["inLS"] and not safety["inDataExports"] and not safety["inDom"] and safety["keySession"] and safety["title"] == "甲库 Alpha",
                    safety,
                )
                raw_final6 = raw_idb(p6)
                alpha_final = libs_by_id(raw_final6)[alpha_rec["id"]]
                beta_final = libs_by_id(raw_final6)[beta_rec["id"]]
                check(
                    "Copilot conversations never modify library documents or dirty state",
                    canon(alpha_final["doc"]) == canon(raw6_0["libs"] and libs_by_id(raw6_0)[alpha_rec["id"]]["doc"])
                    and canon(beta_final["doc"]) == canon(libs_by_id(raw6_0)[beta_rec["id"]]["doc"])
                    and alpha_final["dirty"] is False and beta_final["dirty"] is False,
                )
                check("Copilot isolation flow produced no page errors", len(errors6) == 0, errors6)
                ctx6.close()
            finally:
                server.shutdown()
                server.server_close()

            # ==================================================================
            # 9. Mobile + dark theme manager and JSON choice modal layout
            # ==================================================================
            print("== 9. mobile dark theme library & JSON choice modals ==")
            ctx7 = browser.new_context(viewport={"width": 390, "height": 844}, color_scheme="dark", offline=True)
            p7 = ctx7.new_page()
            errors7: list[str] = []
            p7.on("pageerror", lambda e: errors7.append(str(e)))
            p7.goto(URL, wait_until="load")
            p7.wait_for_timeout(1200)
            wait_boot(p7)
            check("mobile context loads dark theme", p7.evaluate("() => document.documentElement.dataset.theme") == "dark")
            p7.locator('[data-act="more"]').click()
            p7.wait_for_timeout(140)
            more_labels = p7.evaluate("() => [...document.querySelectorAll('#menu button span')].map(e => e.textContent)")
            check("mobile more menu provides knowledge-base manager entry", "知识库管理…" in more_labels, more_labels)
            p7.locator("#menu button", has_text="知识库管理…").click()
            p7.wait_for_function("() => !document.getElementById('libModal').hidden", timeout=5000)
            p7.wait_for_timeout(200)
            mg = p7.evaluate(
                """() => {
                    const r = el => { const b = el.getBoundingClientRect(); return {x:b.x,y:b.y,w:b.width,h:b.height,right:b.right,bottom:b.bottom}; };
                    const card = document.querySelector('#libModal .lib-card');
                    const list = document.getElementById('libList');
                    const first = document.querySelector('#libList .lib-item');
                    return {
                        vw: innerWidth, vh: innerHeight, card: r(card), list: r(list), first: first ? r(first) : null,
                        overflowX: card.scrollWidth - card.clientWidth,
                        cardBg: getComputedStyle(card).backgroundColor,
                        nameColor: getComputedStyle(document.querySelector('#libList .lib-name')).color
                    };
                }"""
            )
            inside_lib = all(
                mg[k] is not None and mg[k]["x"] >= -0.5 and mg[k]["y"] >= -0.5 and mg[k]["right"] <= mg["vw"] + 0.5 and mg[k]["bottom"] <= mg["vh"] + 0.5
                for k in ("card", "list", "first")
            )
            check(
                "mobile dark manager fits viewport without horizontal overflow and uses dark readable surfaces",
                inside_lib and mg["overflowX"] <= 1 and mg["card"]["w"] <= mg["vw"] and mg["card"]["h"] <= mg["vh"]
                and rgb_luma(mg["cardBg"]) < 90 and rgb_luma(mg["nameColor"]) > 150,
                mg,
            )
            p7.screenshot(path=str(ART / "libraries-mobile-manager-dark.png"))
            p7.keyboard.press("Escape")
            p7.wait_for_timeout(140)
            check("mobile Escape closes manager", p7.locator("#libModal").is_hidden())

            # JSON choice modal on mobile dark
            clear_toast(p7)
            upload_file(p7, "mobile-json.json", json.dumps({"meta": {"title": "移动 JSON"}, "root": {"id": "mr", "text": "移动根", "children": []}}, ensure_ascii=False))
            wait_json_choice(p7)
            jg = p7.evaluate(
                """() => {
                    const r = el => { const b = el.getBoundingClientRect(); return {x:b.x,y:b.y,w:b.width,h:b.height,right:b.right,bottom:b.bottom}; };
                    const card = document.querySelector('#jsonImportModal .card');
                    return {
                        vw: innerWidth, vh: innerHeight, card: r(card),
                        cancel: r(document.getElementById('jsonImportCancel')), ok: r(document.getElementById('jsonImportOk')),
                        newOpt: r(document.getElementById('jsonImportNew').closest('.json-import-opt')),
                        replaceOpt: r(document.getElementById('jsonImportReplace').closest('.json-import-opt')),
                        overflowX: card.scrollWidth - card.clientWidth,
                        cardBg: getComputedStyle(card).backgroundColor,
                        titleColor: getComputedStyle(document.getElementById('jsonImportTitle')).color
                    };
                }"""
            )
            inside_json = all(
                jg[k]["x"] >= -0.5 and jg[k]["y"] >= -0.5 and jg[k]["right"] <= jg["vw"] + 0.5 and jg[k]["bottom"] <= jg["vh"] + 0.5
                for k in ("card", "cancel", "ok", "newOpt", "replaceOpt")
            )
            check(
                "mobile dark JSON choice modal fits viewport with both options reachable and no overflow",
                inside_json and jg["overflowX"] <= 1 and jg["card"]["w"] <= jg["vw"] and jg["card"]["h"] <= jg["vh"]
                and rgb_luma(jg["cardBg"]) < 90 and rgb_luma(jg["titleColor"]) > 150,
                jg,
            )
            p7.screenshot(path=str(ART / "libraries-mobile-json-choice-dark.png"))
            p7.locator("#jsonImportCancel").click()
            wait_toast(p7, "已取消导入，当前知识库未修改", err=False)
            check("mobile cancel closes JSON choice without adding a library", p7.locator("#jsonImportModal").is_hidden() and len(raw_idb(p7)["libs"]) == 1)
            check("mobile flow produced no page errors", len(errors7) == 0, errors7)
            ctx7.close()

        passed = sum(1 for _, ok, _ in checks if ok)
        failed = len(checks) - passed
        print(f"\nLIBRARIES RESULT: {passed} passed, {failed} failed")
        if failed:
            for name, ok, detail in checks:
                if not ok:
                    print(f"  FAILED: {name}  [{detail}]")
        return 0 if failed == 0 else 1
    except Exception as exc:
        print(f"\nLIBRARIES ERROR: {type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
