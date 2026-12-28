#!/usr/bin/env python3
"""Browser acceptance tests for MindCanvas Knowledge Copilot M3.1.

Verifies the human-reviewed "AI add-node proposal" workflow in the real
single-file ``mindcanvas.html`` opened from ``file://``:

* proposal-mode entry, preserved read-only defaults, unconfigured behaviour;
* structured JSON proposals over mocked OpenAI-compatible SSE (fenced JSON,
  prefix/suffix extraction, chunked streaming, gated streaming bubble,
  parsing failures, non-SSE, HTTP errors, SSE errors, missing [DONE], empty
  responses and user stop);
* strict validation / blocked reasons (unknown fields, top-level extras,
  missing proposals, non child/sibling ops, invalid positions, empty titles,
  bad notes/tags, root siblings, unknown or out-of-context targets, limits),
  redaction and untrusted-HTML-as-text safety;
* per-item editing, accept / reject / restore, accept != execute;
* final confirmation view, pre-confirm data invariants, cancel in review and
  confirmation, Esc layering, settings overlay, panel close / reopen restore;
* target-change protection (title, note, child list, sibling list, deletion,
  doc replacement) with latched stale batches, confirm-page blocking and
  rejected-item staleness not latching the whole batch;
* writing child / sibling nodes with normalized note + tags, same-target
  ordering (child append, sibling before/after groups), rejected / pending /
  blocked exclusion, independent per-item undo / redo;
* normal read-only chat history excludes proposal turns; API key never leaks
  into the document, storage, exports, DOM or error output;
* light/dark themes and 390x844 touch layout.

All model replies come from a local threaded mock server started by this
script. This is front-end / workflow acceptance only, not a real external
model API test.

Usage:
    python -X utf8 tests/copilot_write.py
    python -X utf8 tests/copilot_write.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/copilot_write.py
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
ART = ROOT / "tests" / "artifacts"
SECRET = "sk-write-secret-abcdef123456"

FIXTURE = {
    "format": "mindcanvas",
    "version": "1.0",
    "meta": {"title": "提案验收导图"},
    "layout": "right",
    "root": {
        "id": "root",
        "text": "根主题",
        "note": "根备注",
        "children": [
            {
                "id": "a",
                "text": "节点A",
                "note": "A 的备注",
                "tags": ["t1"],
                "customKeep": "keep-me",
                "children": [
                    {"id": "a1", "text": "A1", "children": []},
                    {"id": "a2", "text": "A2 已有备注", "note": "A2 备注", "children": []},
                ],
            },
            {"id": "b", "text": "节点B", "children": [{"id": "b1", "text": "B1"}]},
            {"id": "c", "text": "节点C"},
        ],
    },
    "relations": [{"id": "rel-ab", "from": "a", "to": "b", "label": "关联"}],
}


def doc_signature(doc: dict) -> str:
    """Mirror the runtime's cpDocSignature: node count, relation count, titles and note lengths."""
    parts: list[str] = []

    def walk(n: dict) -> None:
        parts.append("|%s:%s:%d" % (n.get("id", ""), n.get("text", ""), len(n.get("note", "") or "")))
        for c in n.get("children") or []:
            walk(c)

    if doc.get("root"):
        walk(doc["root"])
    return "%d:%d%s" % (len(parts), len(doc.get("relations") or []), "".join(parts))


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


def start_mock_server():
    """Threaded OpenAI-compatible mock (CORS, SSE, gate/slow/http error specs)."""
    state = {"requests": [], "lock": threading.Lock(), "replies": {}, "gate": threading.Event()}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _record(self, rec):
            with state["lock"]:
                state["requests"].append(rec)

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, Accept")
            self.send_header("Access-Control-Allow-Private-Network", "true")
            self.send_header("Access-Control-Max-Age", "600")

        def _chunk(self, data: bytes):
            self.wfile.write(("%X\r\n" % len(data)).encode("ascii") + data + b"\r\n")
            self.wfile.flush()

        def _end_chunks(self):
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

        def _send_json(self, status, payload):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._cors()
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def _sse_start(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self._cors()
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

        def _event(self, content):
            obj = {"choices": [{"delta": {"content": content}, "finish_reason": None}]}
            return ("data: " + json.dumps(obj, ensure_ascii=False) + "\r\n\r\n").encode("utf-8")

        def _sse_wire(self, content):
            wire = b": keep-alive\r\n\r\n"
            for i in range(0, len(content), 19):
                wire += self._event(content[i : i + 19])
            wire += b"data: [DONE]\r\n\r\n"
            return wire

        def _write_wire(self, wire, chunk=11, delay=0.007):
            for i in range(0, len(wire), chunk):
                self._chunk(wire[i : i + chunk])
                if delay:
                    time.sleep(delay)

        def do_OPTIONS(self):
            self._record({"method": "OPTIONS", "path": self.path})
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
            token = self.headers.get("Authorization", "").replace("Bearer ", "")
            self._record(
                {
                    "method": "POST",
                    "path": self.path,
                    "authorization": self.headers.get("Authorization", ""),
                    "body": body,
                }
            )
            if not self.path.split("?", 1)[0].endswith("/chat/completions"):
                self._send_json(404, {"error": {"message": "not found"}})
                return
            messages = body.get("messages") if isinstance(body, dict) else []
            last = ""
            for m in reversed(messages or []):
                if isinstance(m, dict) and m.get("role") == "user":
                    last = str(m.get("content", ""))
                    break
            key = None
            mm = re.search(r"PROP:([\w-]+)", last)
            if mm:
                key = "PROP:" + mm.group(1)
            else:
                mm = re.search(r"CHAT:([\w-]+)", last)
                if mm:
                    key = "CHAT:" + mm.group(1)
            with state["lock"]:
                spec = copy.deepcopy(state["replies"].get(key)) if key else None
            if spec is None:
                spec = {"kind": "sse", "content": "普通只读回答。"}
            kind = spec.get("kind", "sse")
            if kind == "http":
                payload = json.loads(json.dumps(spec.get("payload", {}), ensure_ascii=False).replace("{AUTH_KEY}", token))
                self._send_json(spec.get("status", 500), payload)
                return
            if kind == "non-sse":
                self._send_json(200, {"choices": [{"message": {"content": spec.get("content", "")}}]})
                return
            self._sse_start()
            try:
                if kind == "sse-error":
                    msg = spec.get("message", "upstream exploded").replace("{AUTH_KEY}", token)
                    self._chunk(("data: " + json.dumps({"error": {"message": msg}}, ensure_ascii=False) + "\r\n\r\n").encode("utf-8"))
                    self._chunk(b"data: [DONE]\r\n\r\n")
                elif kind == "nodone":
                    self._chunk(self._event(spec.get("content", "")))
                elif kind == "empty":
                    self._chunk(b"data: [DONE]\r\n\r\n")
                elif kind == "gated":
                    self._chunk(self._event(spec.get("first", "")))
                    state["gate"].wait(spec.get("wait", 6.0))
                    self._write_wire(self._sse_wire(spec.get("content", "")), chunk=17, delay=0.006)
                elif kind == "slow":
                    self._chunk(self._event(spec.get("first", "")))
                    time.sleep(spec.get("wait", 3.0))
                    self._write_wire(self._sse_wire(spec.get("second", "")), chunk=17, delay=0)
                else:
                    self._write_wire(self._sse_wire(spec.get("content", "")), chunk=spec.get("chunk", 11), delay=spec.get("delay", 0.007))
                self._end_chunks()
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


def find_node(doc: dict, nid: str) -> dict | None:
    def walk(n):
        if n.get("id") == nid:
            return n
        for c in n.get("children") or []:
            r = walk(c)
            if r:
                return r
        return None

    return walk(doc["root"])


def child_ids(node: dict) -> list[str]:
    return [c.get("id") for c in (node.get("children") or [])]


def find_parent(doc: dict, nid: str) -> dict | None:
    def walk(parent):
        for c in parent.get("children") or []:
            if c.get("id") == nid:
                return parent
            r = walk(c)
            if r:
                return r
        return None

    return walk(doc["root"])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    args = ap.parse_args()

    chrome = find_browser()
    if not chrome:
        print("No Chrome/Edge found; set CHROME_PATH")
        return 2

    ART.mkdir(parents=True, exist_ok=True)
    server, server_state = start_mock_server()
    port = server.server_port
    base_url = f"http://127.0.0.1:{port}/v1"

    checks: list[tuple[str, bool, str]] = []
    page_errors: list[str] = []
    console_logs: list[tuple[str, str, str]] = []

    def check(name: str, cond: bool, detail: object = "") -> None:
        checks.append((name, bool(cond), str(detail)))
        print(("  ok    " if cond else "  FAIL  ") + name + (f"  [{detail}]" if detail and not cond else ""))

    def attach(page, tag: str) -> None:
        page.on("pageerror", lambda e, tag=tag: page_errors.append(f"{tag}: {e}"))
        page.on("console", lambda m, tag=tag: console_logs.append((tag, m.type, m.text)))

    def post_requests() -> list[dict]:
        with server_state["lock"]:
            return [r for r in server_state["requests"] if r.get("method") == "POST"]

    def last_post() -> dict:
        posts = post_requests()
        return posts[-1] if posts else {}

    def poll(fn, pred, desc: str, timeout: float = 12.0, interval: float = 0.05):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            last = fn()
            if pred(last):
                return last
            time.sleep(interval)
        raise AssertionError(f"timeout waiting for {desc}; last={last!r}")

    def queue(key: str, spec: dict) -> None:
        with server_state["lock"]:
            server_state["replies"][key] = spec

    def queue_raw(key: str, raw: str, **kw) -> None:
        queue("PROP:" + key, {"kind": "sse", "content": raw, **kw})

    def proposal_text(proposals, top=None, fenced=False, before="", after="") -> str:
        obj = dict(top or {})
        obj["proposals"] = proposals
        raw = json.dumps(obj, ensure_ascii=False)
        if fenced:
            raw = "```json\n" + raw + "\n```"
        return before + raw + after

    def data(page) -> dict:
        return page.evaluate("() => MindCanvas.getData()")

    def state(page) -> dict:
        return page.evaluate("() => MindCanvas.getState()")

    def messages(page) -> list[dict]:
        return page.evaluate(
            """() => [...document.querySelectorAll('#cpMessages .cp-msg')].map(row => {
                const meta = row.querySelector('.cp-msg-meta');
                return {
                    role: row.classList.contains('user') ? 'user' : 'assistant',
                    error: row.classList.contains('error'),
                    bubble: row.querySelector('.cp-bubble')?.innerText || '',
                    meta: (meta && !meta.hidden) ? meta.innerText : '',
                    typing: !!row.querySelector('.cp-typing')
                };
            })"""
        )

    def notices(page) -> list[str]:
        return page.evaluate("() => [...document.querySelectorAll('#cpMessages .cp-notice')].map(n => n.innerText)")

    def view_state(page) -> dict:
        return page.evaluate(
            """() => {
                const q = s => document.querySelector(s);
                const vis = s => { const el = q(s); return !!el && !el.hidden; };
                return {
                    panelOpen: !q('#copilotPanel').hidden,
                    chat: vis('#cpChatView'), settings: vis('#cpSettingsView'), context: vis('#cpContextView'),
                    proposal: vis('#cpProposalView'), confirm: vis('#cpConfirmView'),
                    hint: q('#cpFootHint').textContent,
                    btnText: q('#cpProposalBtn').textContent,
                    btnPressed: q('#cpProposalBtn').getAttribute('aria-pressed'),
                    btnDisabled: q('#cpProposalBtn').disabled,
                    placeholder: q('#cpInput').placeholder,
                    emptyText: q('#cpEmptyText').textContent,
                    emptyHidden: q('#cpEmpty').hidden,
                    modelLabel: q('#cpModelLabel').textContent,
                    settingsMsg: q('#cpSettingsMsg').textContent,
                    toast: q('#toast').textContent,
                    toastShown: q('#toast').classList.contains('show'),
                    toastErr: q('#toast').classList.contains('err')
                };
            }"""
        )

    def props_state(page) -> dict:
        return page.evaluate(
            """() => {
                const q = s => document.querySelector(s);
                const txt = s => (q(s) ? q(s).textContent : '');
                return {
                    meta: txt('#cpProposalMeta'),
                    summary: txt('#cpProposalSummary'),
                    warnShown: !q('#cpProposalWarn').hidden,
                    warn: txt('#cpProposalWarn'),
                    nextDisabled: q('#cpProposalNext').disabled,
                    nextText: txt('#cpProposalNext'),
                    blockedShown: !q('#cpProposalBlockedWrap').hidden,
                    blockedTitle: txt('#cpProposalBlockedTitle'),
                    blocked: [...document.querySelectorAll('#cpProposalBlocked .cp-blocked-item')].map(x => x.innerText),
                    emptyShown: !!q('#cpProposalList .cp-write-empty'),
                    emptyText: q('#cpProposalList .cp-write-empty') ? q('#cpProposalList .cp-write-empty').innerText : '',
                    cards: [...document.querySelectorAll('#cpProposalList .cp-prop-card')].map(card => ({
                        idx: card.dataset.propIdx,
                        cls: card.className,
                        status: card.querySelector('.cp-prop-status')?.textContent || '',
                        op: card.querySelector('.cp-prop-op')?.textContent || '',
                        target: card.querySelector('.cp-prop-target')?.innerText || '',
                        title: card.querySelector('[data-prop-field=title]')?.value ?? '',
                        note: card.querySelector('[data-prop-field=note]')?.value ?? '',
                        tags: card.querySelector('[data-prop-field=tags]')?.value ?? '',
                        disabled: [...card.querySelectorAll('[data-prop-field]')].every(i => i.disabled),
                        buttons: [...card.querySelectorAll('[data-prop-act]')].map(b => ({act: b.dataset.propAct, label: b.textContent, disabled: b.disabled})),
                        error: card.querySelector('[data-prop-err]')?.textContent || '',
                        staleText: card.querySelector('.cp-prop-error:not([data-prop-err])')?.textContent || ''
                    }))
                };
            }"""
        )

    def confirm_state(page) -> dict:
        return page.evaluate(
            """() => {
                const q = s => document.querySelector(s);
                const txt = s => (q(s) ? q(s).textContent : '');
                return {
                    meta: txt('#cpConfirmMeta'), summary: txt('#cpConfirmSummary'),
                    warnShown: !q('#cpConfirmWarn').hidden, warn: txt('#cpConfirmWarn'),
                    applyDisabled: q('#cpConfirmApply').disabled, applyText: txt('#cpConfirmApply'),
                    items: [...document.querySelectorAll('#cpConfirmList .cp-confirm-item')].map(x => x.innerText),
                    emptyShown: !!q('#cpConfirmList .cp-write-empty'),
                    emptyText: q('#cpConfirmList .cp-write-empty') ? q('#cpConfirmList .cp-write-empty').innerText : ''
                };
            }"""
        )

    def rect(page, sel: str) -> dict | None:
        return page.evaluate(
            """(sel) => { const el = document.querySelector(sel); if (!el) return null;
                const r = el.getBoundingClientRect();
                return {left:r.left, top:r.top, right:r.right, bottom:r.bottom, width:r.width, height:r.height}; }""",
            sel,
        )

    def inside(r: dict | None, box: dict, tol: float = 1.0) -> bool:
        return bool(r) and r["left"] >= box["left"] - tol and r["top"] >= box["top"] - tol and r["right"] <= box["right"] + tol and r["bottom"] <= box["bottom"] + tol

    def ensure_panel(page) -> None:
        if page.locator("#copilotPanel").is_hidden():
            page.locator("#copilotOrb").click()
            page.wait_for_timeout(170)

    def reset_proposal_ui(page) -> None:
        ensure_panel(page)
        for _ in range(10):
            st = view_state(page)
            if st["settings"]:
                page.locator("#cpSettingsCancel").click()
                page.wait_for_timeout(80)
            elif st["context"]:
                page.locator("#cpContextBack").click()
                page.wait_for_timeout(80)
            elif st["confirm"]:
                page.locator("#cpConfirmCancel").click()
                page.wait_for_timeout(100)
            elif st["proposal"]:
                page.locator("#cpProposalCancel").click()
                page.wait_for_timeout(100)
            else:
                break
        st = view_state(page)
        if st["btnText"].startswith("继续审核提案"):
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(110)
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)
        elif st["btnPressed"] == "true":
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(80)
        if page.locator("#cpConfirmView").is_visible():
            page.locator("#cpConfirmCancel").click()
            page.wait_for_timeout(100)
        if page.locator("#cpProposalView").is_visible():
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(100)
        if page.locator("#cpSettingsView").is_visible():
            page.locator("#cpSettingsCancel").click()
            page.wait_for_timeout(80)
        if page.locator("#cpContextView").is_visible():
            page.locator("#cpContextBack").click()
            page.wait_for_timeout(80)

    def load_fixture(page, doc=None, wait: int = 420) -> dict:
        reset_proposal_ui(page)
        page.evaluate("(d) => MindCanvas.load(d)", doc or FIXTURE)
        page.wait_for_timeout(wait)
        return data(page)

    def configure(page, key: str = SECRET, model: str = "mock-model") -> None:
        ensure_panel(page)
        if page.locator("#cpSettingsView").is_hidden():
            page.locator("#cpSettingsBtn").click()
            page.wait_for_timeout(90)
        page.locator("#cpBaseUrl").fill(base_url)
        page.locator("#cpApiKey").fill(key)
        page.locator("#cpModel").fill(model)
        page.locator("#cpSettingsSave").click()
        page.wait_for_timeout(170)

    def send(page, text: str) -> None:
        page.locator("#cpInput").fill(text)
        page.locator("#cpInput").press("Enter")

    def wait_idle(page, timeout: float = 12.0) -> None:
        poll(lambda: page.locator("#cpStop").is_hidden(), bool, "generation idle", timeout=timeout)

    def wait_turn(page, before: int, timeout: float = 12.0) -> dict:
        poll(
            lambda: (len(messages(page)), page.locator("#cpStop").is_hidden()),
            lambda st: st[0] >= before + 2 and st[1],
            "turn finished",
            timeout=timeout,
        )

        def settled():
            ms = messages(page)
            if len(ms) < before + 2:
                return None
            if ms[-1]["role"] == "assistant" and not ms[-1]["typing"]:
                return ms
            return None

        ms = poll(settled, bool, "assistant settled", timeout=4.0)
        return ms[-1]

    def wait_review(page, timeout: float = 12.0) -> dict:
        poll(lambda: (view_state(page)["proposal"], page.locator("#cpStop").is_hidden()), lambda st: st[0] and st[1], "proposal review view", timeout=timeout)
        page.wait_for_timeout(60)
        return props_state(page)

    def enter_proposal_mode(page) -> None:
        st = view_state(page)
        if st["btnText"].startswith("继续审核提案"):
            raise AssertionError("unexpected active proposal batch before sending: " + st["btnText"])
        if st["btnPressed"] != "true":
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(70)

    def start_proposal(page, key: str, proposals=None, *, raw=None, fenced=False, before="", after="", top=None, cue="新增建议") -> int:
        text = raw if raw is not None else proposal_text(proposals if proposals is not None else [], top=top, fenced=fenced, before=before, after=after)
        queue_raw(key, text)
        enter_proposal_mode(page)
        n0 = len(messages(page))
        send(page, f"PROP:{key} {cue}")
        wait_review(page)
        return n0

    def send_proposal_custom(page, key: str, spec: dict) -> int:
        queue("PROP:" + key, spec)
        enter_proposal_mode(page)
        n0 = len(messages(page))
        send(page, f"PROP:{key} 测试请求")
        return n0

    def wait_error_turn(page, before: int, timeout: float = 12.0) -> dict:
        m = wait_turn(page, before, timeout)
        assert m["error"], m
        return m

    def click_prop(page, idx: int, act: str) -> None:
        page.locator(f'#cpProposalList .cp-prop-card[data-prop-idx="{idx}"] [data-prop-act="{act}"]').click()
        page.wait_for_timeout(70)

    def fill_prop(page, idx: int, field: str, value: str) -> None:
        page.locator(f'#cpProposalList .cp-prop-card[data-prop-idx="{idx}"] [data-prop-field="{field}"]').fill(value)
        page.wait_for_timeout(45)

    def blur(page) -> None:
        page.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")

    def edit_node_title(page, nid: str, text: str) -> None:
        blur(page)
        page.evaluate("(id) => MindCanvas.select(id)", nid)
        page.wait_for_timeout(90)
        page.keyboard.press("F2")
        page.wait_for_function("() => document.querySelector('#editor').style.display !== 'none'", timeout=3000)
        page.locator("#editor").fill(text)
        page.locator("#editor").press("Enter")
        page.wait_for_timeout(230)

    def set_node_note(page, nid: str, text: str) -> None:
        blur(page)
        page.evaluate("(id) => MindCanvas.select(id)", nid)
        page.wait_for_timeout(100)
        page.locator('#toolbar [data-act="inspector"]').click()
        page.wait_for_function("() => !document.querySelector('#inspector').hidden", timeout=3000)
        page.wait_for_timeout(60)
        page.locator("#fNote").fill(text)
        page.wait_for_timeout(140)
        page.keyboard.press("Escape")
        page.wait_for_timeout(180)

    def active_prop(page) -> dict:
        return page.evaluate(
            """() => {
                const a = document.activeElement;
                if (!a) return {tag: '', id: '', act: '', field: '', idx: ''};
                const card = a.closest ? a.closest('.cp-prop-card') : null;
                return {tag: a.tagName || '', id: a.id || '', act: (a.dataset && a.dataset.propAct) || '',
                    field: (a.dataset && a.dataset.propField) || '', idx: card ? (card.dataset.propIdx || '') : ''};
            }"""
        )

    def add_child_via_keyboard(page, parent_id: str, text: str) -> None:
        blur(page)
        page.evaluate("(id) => MindCanvas.select(id)", parent_id)
        page.wait_for_timeout(90)
        page.keyboard.press("Tab")
        page.wait_for_function("() => document.querySelector('#editor').style.display !== 'none'", timeout=3000)
        page.locator("#editor").fill(text)
        page.locator("#editor").press("Enter")
        page.wait_for_timeout(230)

    def add_sibling_via_keyboard(page, node_id: str, text: str) -> None:
        blur(page)
        page.evaluate("(id) => MindCanvas.select(id)", node_id)
        page.wait_for_timeout(90)
        page.keyboard.press("Enter")
        page.wait_for_function("() => document.querySelector('#editor').style.display !== 'none'", timeout=3000)
        page.locator("#editor").fill(text)
        page.locator("#editor").press("Enter")
        page.wait_for_timeout(230)

    def delete_node_via_keyboard(page, nid: str) -> None:
        blur(page)
        page.evaluate("(id) => MindCanvas.select(id)", nid)
        page.wait_for_timeout(90)
        page.keyboard.press("Delete")
        page.wait_for_timeout(230)

    def undo_once(page) -> None:
        blur(page)
        page.keyboard.press("Control+z")
        page.wait_for_timeout(130)

    def redo_once(page) -> None:
        blur(page)
        page.keyboard.press("Control+y")
        page.wait_for_timeout(130)

    browser = None
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)
            ctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=False)
            page = ctx.new_page()
            attach(page, "desktop")
            page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            page.wait_for_timeout(800)

            # ==================================================================
            # 1. Entry, preserved read-only defaults, unconfigured behaviour
            # ==================================================================
            print("\n== 1. proposal entry / read-only defaults / unconfigured ==")
            check("copilot panel starts hidden with the fixed Orb available", page.locator("#copilotPanel").is_hidden() and page.locator("#copilotOrb").is_visible())
            ensure_panel(page)
            st = view_state(page)
            check(
                "default chat view keeps read-only footer, context bar and placeholder",
                st["chat"] and st["hint"] == "只读上下文 · 不修改导图" and st["btnText"] == "＋ 新增节点提案" and st["btnPressed"] == "false"
                and st["placeholder"] == "输入消息…（Enter 发送）" and page.locator("#cpContextBar").inner_text().find("只读") >= 0,
                st,
            )
            check(
                "unconfigured empty state preserves read-only wording and mentions no map mutation",
                page.locator("#cpEmptyText").inner_text().find("不会修改导图内容") >= 0 and page.locator("#cpEmptyText").inner_text().find("只读当前导图") >= 0,
                page.locator("#cpEmptyText").inner_text(),
            )
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(90)
            st = view_state(page)
            check(
                "clicking the proposal button switches footer, button, placeholder and empty wording",
                st["btnText"] == "退出提案模式" and st["btnPressed"] == "true" and st["hint"] == "提案模式 · 确认后才写入"
                and st["placeholder"].find("提案") >= 0 and st["emptyText"].find("新增节点提案模式") >= 0 and st["emptyText"].find("确认前不会修改导图") >= 0,
                st,
            )
            before_msgs = len(messages(page))
            posts_before = len(post_requests())
            send(page, "PROP:nokey 没有配置模型时的提案")
            page.wait_for_timeout(180)
            st = view_state(page)
            check(
                "unconfigured proposal send opens settings and makes no request or document change",
                st["settings"] and st["settingsMsg"] == "请先填写 Base URL、API Key 与 Model 后再开始对话。" and len(post_requests()) == posts_before and len(messages(page)) == before_msgs and data(page)["root"]["id"] == "root",
                (st, len(post_requests()), len(messages(page))),
            )
            page.locator("#cpSettingsCancel").click()
            page.wait_for_timeout(100)
            st = view_state(page)
            check("cancelling settings from proposal mode returns to chat with proposal mode still on", st["chat"] and st["btnPressed"] == "true" and st["hint"] == "提案模式 · 确认后才写入", st)
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(90)
            st = view_state(page)
            check(
                "exiting proposal mode restores default read-only hints and wording",
                st["btnText"] == "＋ 新增节点提案" and st["btnPressed"] == "false" and st["hint"] == "只读上下文 · 不修改导图"
                and st["placeholder"] == "输入消息…（Enter 发送）" and st["emptyText"].find("不会修改导图内容") >= 0,
                st,
            )

            # Configure against the local mock.
            configure(page)
            st = view_state(page)
            check(
                "saving local API settings closes settings and keeps default read-only footer",
                st["chat"] and not st["settings"] and st["modelLabel"] == "mock-model" and st["hint"] == "只读上下文 · 不修改导图",
                st,
            )
            check(
                "configured empty state still describes read-only chat",
                page.locator("#cpEmptyText").inner_text().find("只读当前导图") >= 0 and page.locator("#cpEmptyText").inner_text().find("不会修改导图内容") >= 0,
                page.locator("#cpEmptyText").inner_text(),
            )

            # ------------------------------------------------------------------
            # 1b. Normal read-only chat still uses the read-only path
            # ------------------------------------------------------------------
            default_doc = data(page)
            queue("CHAT:h1", {"kind": "sse", "content": "普通只读回答一。"})
            n0 = len(messages(page))
            send(page, "CHAT:h1 普通问题一")
            m = wait_turn(page, n0)
            body = last_post().get("body") or {}
            check(
                "normal chat sends the read-only system prompt and user message only",
                body.get("stream") is True and len(body.get("messages") or []) == 2
                and "只读知识库助手" in body["messages"][0]["content"] and "本阶段只读" in body["messages"][0]["content"]
                and "新增节点提案" not in body["messages"][0]["content"]
                and body["messages"][1] == {"role": "user", "content": "CHAT:h1 普通问题一"}
                and m["bubble"] == "普通只读回答一。" and not m["error"],
                body.get("messages"),
            )
            check("normal read-only chat does not modify the document", data(page) == default_doc)
            check("default footer remains read-only after normal chat", view_state(page)["hint"] == "只读上下文 · 不修改导图" and view_state(page)["btnPressed"] == "false")

            # ==================================================================
            # 2. Gated proposal streaming, review editing, accept/reject, cancel,
            #    confirm preview, pre-confirm invariants, history filtering
            # ==================================================================
            print("\n== 2. streaming proposal, review edit/accept/reject, confirm view & history ==")
            orig = load_fixture(page)
            check("fixture loaded cleanly for proposal flow", find_node(orig, "a").get("customKeep") == "keep-me" and child_ids(find_node(orig, "a")) == ["a1", "a2"] and len(orig.get("relations") or []) == 1, orig)

            # Gated streaming: hold the second half until typing bubble is verified.
            server_state["gate"].clear()
            queue("PROP:gate", {"kind": "gated", "first": '{"proposals":[{"op":"child","targetId":"a","title":"流式', "content": '提案","note":"流式备注","tags":["stream"]}]}', "wait": 8.0})
            enter_proposal_mode(page)
            n0 = len(messages(page))
            send(page, "PROP:gate 流式提案")
            typing_msg = poll(
                lambda: messages(page),
                lambda ms: len(ms) >= n0 + 2 and ms[-1]["role"] == "assistant" and ms[-1]["typing"],
                "typing bubble while proposal stream is held",
                timeout=5.0,
            )[-1]
            check(
                "proposal streaming bubble shows only typing dots, not partial JSON or the review view",
                typing_msg["typing"] and typing_msg["bubble"].strip() == "" and "proposals" not in typing_msg["bubble"] and not view_state(page)["proposal"] and not view_state(page)["confirm"],
                typing_msg,
            )
            server_state["gate"].set()
            ps = wait_review(page)
            ms = messages(page)
            st = view_state(page)
            check(
                "gated stream completes into a review batch and replaces the typing bubble with a summary",
                len(ps["cards"]) == 1 and ps["cards"][0]["status"] == "待审核" and ps["cards"][0]["title"] == "流式提案" and ps["cards"][0]["note"] == "流式备注" and ps["cards"][0]["tags"] == "stream"
                and not ms[-1]["typing"] and ms[-1]["bubble"] == "已生成 1 条待审核提案。请在审核页逐项接受或拒绝；接受不等于执行，最终确认前不会修改知识库。",
                (ps, ms[-1]),
            )
            check(
                "user proposal turn is marked with proposal mode metadata",
                ms[-2]["role"] == "user" and "新增节点提案模式（最终确认前不写入）" in ms[-2]["meta"] and "PROP:gate" in ms[-2]["bubble"],
                ms[-2],
            )
            req_body = last_post().get("body") or {}
            sys_prompt = (req_body.get("messages") or [{}])[0].get("content", "")
            check(
                "proposal requests use a dedicated proposal system prompt + context, not the read-only prompt or chat history",
                len(req_body.get("messages") or []) == 2 and req_body.get("stream") is True and req_body.get("model") == "mock-model"
                and "新增节点提案" in sys_prompt and "只能提出新增子节点或新增同级节点" in sys_prompt and "【本轮知识上下文】" in sys_prompt and "id=a" in sys_prompt
                and "只读知识库助手" not in sys_prompt and "本阶段只读" not in sys_prompt
                and "PROP:gate 流式提案" in req_body["messages"][1]["content"] and "CHAT:h1" not in req_body["messages"][1]["content"],
                req_body,
            )
            check(
                "review view starts with pending item, disabled next button and meta/summary",
                ps["meta"].startswith("批次 #") and ps["meta"].endswith("可审核 1 条 · 已接受 0 条") and not ps["blockedShown"] and not ps["emptyShown"]
                and ps["nextDisabled"] and ps["nextText"] == "下一步：最终确认"
                and ps["summary"] == "共 1 条可审核提案 · 已接受 0 · 已拒绝 0 · 待审核 1。请至少接受一条有效提案后再进入最终确认。"
                and "请至少接受一条有效提案后再进入最终确认" in ps["summary"]
                and "挂在" not in ps["summary"] and ps["cards"][0]["target"].find("节点A") >= 0 and ps["cards"][0]["target"].find("追加为目标节点末尾的子节点") >= 0,
                ps,
            )

            # Per-item edits before accepting.
            fill_prop(page, 0, "title", "  编辑后的提案  ")
            fill_prop(page, 0, "note", " 第一行  \n第二行\t ")
            fill_prop(page, 0, "tags", "#alpha, beta、alpha, #gamma")
            ps = props_state(page)
            check(
                "editing title/note/tags updates the review card without touching the document",
                ps["cards"][0]["title"] == "  编辑后的提案  " and ps["cards"][0]["note"] == " 第一行  \n第二行\t " and ps["cards"][0]["tags"] == "#alpha, beta、alpha, #gamma"
                and ps["cards"][0]["status"] == "待审核" and ps["nextDisabled"] and data(page) == orig,
                ps["cards"][0],
            )

            # Accept != execute.
            click_prop(page, 0, "accept")
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "accept marks the card accepted and enables next, still without modifying the document",
                c0["status"] == "已接受" and "status-accepted" in c0["cls"] and ps["nextDisabled"] is False and ps["nextText"] == "下一步：最终确认（1 项）"
                and ps["summary"] == "共 1 条可审核提案 · 已接受 1 · 已拒绝 0 · 待审核 0。接受不等于执行；点击下一步核对最终变更清单并再次确认后才会写入。"
                and data(page) == orig,
                ps,
            )
            check(
                "accepted card exposes accepted/reject/restore actions with the right disabled states",
                [(b["act"], b["disabled"]) for b in c0["buttons"]] == [("accept", True), ("reject", False), ("pending", False)],
                c0["buttons"],
            )

            # Empty title on an accepted item must block next.
            fill_prop(page, 0, "title", "   ")
            ps = props_state(page)
            check(
                "clearing the title of an accepted proposal shows an error and disables next",
                ps["cards"][0]["error"] == "标题不能为空。" and ps["nextDisabled"] and ps["warnShown"] and "标题为空" in ps["warn"]
                and "已接受的提案中有空标题，请修正或拒绝。" in ps["summary"],
                ps,
            )
            fill_prop(page, 0, "title", "编辑后的提案")
            ps = props_state(page)
            check("restoring a non-empty title re-enables next", not ps["nextDisabled"] and ps["cards"][0]["error"] == "" and not ps["warnShown"], ps)

            # Reject, restore to pending, accept again.
            click_prop(page, 0, "reject")
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "reject disables next and shows rejected status + restore action",
                c0["status"] == "已拒绝" and "status-rejected" in c0["cls"] and ps["nextDisabled"]
                and [(b["act"], b["disabled"]) for b in c0["buttons"]] == [("accept", False), ("reject", True), ("pending", False)]
                and ps["summary"].startswith("共 1 条可审核提案 · 已接受 0 · 已拒绝 1 · 待审核 0。请至少接受一条有效提案"),
                ps,
            )
            click_prop(page, 0, "pending")
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "restoring to pending returns the card to pending with accept/reject available",
                c0["status"] == "待审核" and "status-pending" in c0["cls"] and [(b["act"], b["disabled"]) for b in c0["buttons"]] == [("accept", False), ("reject", False)]
                and ps["nextDisabled"] and data(page) == orig,
                c0,
            )
            click_prop(page, 0, "accept")
            ps = props_state(page)
            check("accepting again enables next with edited content preserved", not ps["nextDisabled"] and ps["cards"][0]["title"] == "编辑后的提案" and ps["cards"][0]["status"] == "已接受", ps)

            # Next -> confirm view (pre-confirm invariants + confirm page validation).
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            st = view_state(page)
            cs = confirm_state(page)
            check("next opens the final confirm view", st["confirm"] and not st["proposal"] and not st["chat"], st)
            check(
                "confirm view lists only the accepted item with normalized note/tags and target details",
                len(cs["items"]) == 1 and cs["meta"].startswith("批次 #") and cs["meta"].endswith("将写入 1 项新增节点")
                and "1. 新增子节点" in cs["items"][0] and "新增节点「编辑后的提案」" in cs["items"][0] and "挂在「节点A」下（追加到子节点末尾）" in cs["items"][0]
                and "目标节点：节点A（a）" in cs["items"][0] and "第一行 第二行" in cs["items"][0] and "标签：alpha、beta、gamma" in cs["items"][0]
                and cs["summary"] == "仅以上已接受且通过目标校验的新增节点会在最终确认后写入。"
                and cs["applyDisabled"] is False and cs["applyText"] == "确认写入（1 项）" and not cs["warnShown"] and not cs["emptyShown"],
                cs,
            )
            check("confirm view has not modified the document before final confirmation", data(page) == orig)

            # Esc / Back / settings / close-reopen restoration around confirm.
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
            st = view_state(page)
            ps = props_state(page)
            check(
                "Escape from confirm returns to review with accepted state preserved and no write",
                st["proposal"] and not st["confirm"] and len(ps["cards"]) == 1 and ps["cards"][0]["status"] == "已接受" and data(page) == orig,
                (st, ps),
            )
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
            st = view_state(page)
            check(
                "Escape from review returns to chat and keeps the batch pending",
                st["chat"] and not st["proposal"] and st["btnText"] == "继续审核提案（1）" and st["btnPressed"] == "true" and st["hint"] == "提案模式 · 确认后才写入" and len(notices(page)) == 0 and data(page) == orig,
                st,
            )
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(130)
            check("continue-review button reopens the pending batch", view_state(page)["proposal"] and props_state(page)["cards"][0]["status"] == "已接受")

            page.locator("#cpSettingsBtn").click()
            page.wait_for_timeout(110)
            st = view_state(page)
            check("settings opened from review overlays it (review hidden while settings is shown)", st["settings"] and not st["proposal"] and page.locator("#cpProposalView").is_hidden(), st)
            page.locator("#cpSettingsCancel").click()
            page.wait_for_timeout(110)
            st = view_state(page)
            check("cancelling settings from review restores review", st["proposal"] and not st["settings"] and not st["chat"], st)

            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(120)
            page.locator("#cpSettingsBtn").click()
            page.wait_for_timeout(110)
            check("settings opened from confirm overlays it", view_state(page)["settings"] and page.locator("#cpConfirmView").is_hidden())
            page.keyboard.press("Escape")
            page.wait_for_timeout(140)
            st = view_state(page)
            check("Escape closes settings first and restores the confirm view", st["confirm"] and not st["settings"], st)

            page.locator("#cpCloseBtn").click()
            page.wait_for_timeout(100)
            check("closing the panel hides it without discarding review/confirm state", page.locator("#copilotPanel").is_hidden() and data(page) == orig)
            ensure_panel(page)
            st = view_state(page)
            check("reopening the panel restores the confirm view", st["confirm"] and not st["chat"] and confirm_state(page)["applyText"] == "确认写入（1 项）", st)

            # Cancel from confirm: no write, batch cleared, mode off, toast.
            page.locator("#cpConfirmCancel").click()
            page.wait_for_timeout(140)
            st = view_state(page)
            check(
                "cancelling from the confirm view discards the batch without writing",
                st["chat"] and not st["confirm"] and not st["proposal"] and st["btnText"] == "＋ 新增节点提案" and st["btnPressed"] == "false" and st["hint"] == "只读上下文 · 不修改导图"
                and data(page) == orig and st["toastShown"] and st["toast"] == "已放弃提案，知识库未修改" and len(notices(page)) == 0,
                st,
            )

            # Normal read-only chat after a proposal turn must exclude proposal turns.
            queue("CHAT:h2", {"kind": "sse", "content": "普通只读回答二。"})
            n0 = len(messages(page))
            send(page, "CHAT:h2 普通问题二")
            m = wait_turn(page, n0)
            body = last_post().get("body") or {}
            msgs_body = body.get("messages") or []
            check(
                "normal chat history includes earlier normal turns but excludes proposal-mode user/assistant turns",
                m["bubble"] == "普通只读回答二。" and len(msgs_body) == 4
                and [x["role"] for x in msgs_body] == ["system", "user", "assistant", "user"]
                and "只读知识库助手" in msgs_body[0]["content"] and "新增节点提案" not in msgs_body[0]["content"]
                and msgs_body[1]["content"] == "CHAT:h1 普通问题一" and msgs_body[2]["content"] == "普通只读回答一。" and msgs_body[3]["content"] == "CHAT:h2 普通问题二"
                and all("PROP:gate" not in x["content"] and "已生成 1 条待审核提案" not in x["content"] for x in msgs_body),
                msgs_body,
            )
            dom_msgs = messages(page)
            check(
                "proposal turn rows remain visible in chat history but were filtered from the request",
                len(dom_msgs) == 6 and dom_msgs[2]["role"] == "user" and "PROP:gate" in dom_msgs[2]["bubble"] and dom_msgs[3]["role"] == "assistant" and "已生成 1 条待审核提案" in dom_msgs[3]["bubble"]
                and dom_msgs[-1]["bubble"] == "普通只读回答二。",
                [(x["role"], x["bubble"][:24]) for x in dom_msgs],
            )
            check("read-only chat after proposal turns leaves the document unchanged", data(page) == orig)

            # Fenced JSON, prefix/suffix extraction, cancel in review.
            n0 = start_proposal(page, "fenced", [{"op": "child", "targetId": "a", "title": "围栏提案"}], fenced=True, cue="围栏")
            ps = props_state(page)
            check("fenced JSON proposals parse into a review card", len(ps["cards"]) == 1 and ps["cards"][0]["title"] == "围栏提案" and messages(page)[-1]["bubble"].startswith("已生成 1 条待审核提案"), ps)
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(140)
            st = view_state(page)
            check(
                "cancel in review discards the batch, restores read-only hints and toasts no modification",
                st["chat"] and st["btnPressed"] == "false" and st["btnText"] == "＋ 新增节点提案" and st["hint"] == "只读上下文 · 不修改导图"
                and st["toast"] == "已放弃提案，知识库未修改" and data(page) == orig and len(notices(page)) == 0,
                st,
            )

            start_proposal(page, "prefix", [{"op": "sibling", "targetId": "b", "position": "before", "title": "前后缀提案"}], before="说明文字：", after=" 结束。", cue="前后缀")
            ps = props_state(page)
            check(
                "JSON wrapped in surrounding chatter is extracted; sibling before details render",
                len(ps["cards"]) == 1 and ps["cards"][0]["op"] == "新增同级节点" and ps["cards"][0]["title"] == "前后缀提案" and "放在目标节点之前（新增同级节点）" in ps["cards"][0]["target"] and "节点B" in ps["cards"][0]["target"],
                ps["cards"],
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)
            check("cancel after prefix/suffix batch leaves the document untouched", data(page) == orig)

            # Empty proposals: no batch, summary only, mode remains proposal.
            enter_proposal_mode(page)
            queue_raw("empty", '{"proposals":[]}')
            n0 = len(messages(page))
            send(page, "PROP:empty 无需新增")
            m = wait_turn(page, n0)
            st = view_state(page)
            check(
                "empty proposals show only a summary bubble, create no batch and no notice",
                m["bubble"] == "模型没有提出任何新增节点提案，未创建审核批次；知识库未修改。" and not m["error"]
                and st["chat"] and not st["proposal"] and not st["confirm"] and st["btnPressed"] == "true" and st["btnText"] == "退出提案模式" and st["hint"] == "提案模式 · 确认后才写入"
                and len(notices(page)) == 0 and data(page) == orig,
                (m, st),
            )
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(90)
            check("exiting proposal mode after empty proposals restores the read-only footer", view_state(page)["hint"] == "只读上下文 · 不修改导图" and view_state(page)["btnPressed"] == "false")

            # ==================================================================
            # 3. Strict validation / blocked matrix / limits / untrusted text
            # ==================================================================
            print("\n== 3. validation, blocked reasons, limits, redaction & DOM safety ==")
            orig = load_fixture(page)
            valid_items = [
                {"op": "child", "targetId": "a", "title": "有效一", "note": "  第一行  \r\n第二行\t ", "tags": ["#T1", " T1 ", "", "x" * 60, "T2"]},
                {"op": "sibling", "targetId": "b", "position": "before", "title": "有效二"},
                {"op": "child", "targetId": "a", "title": "有效三", "position": "after"},
                {"op": "sibling", "targetId": "b", "title": "有效四"},
            ]
            blocked_payloads = [
                "oops",
                None,
                [1, 2],
                {"op": "child", "targetId": "a", "title": "越权更新", "update": {"title": "x"}},
                {"op": "update", "targetId": "a", "title": "x"},
                {"op": "delete", "targetId": "a"},
                {"op": "move", "targetId": "a", "title": "x"},
                {"op": "child", "title": "缺目标"},
                {"op": "child", "targetId": "   ", "title": "空目标"},
                {"op": "child", "targetId": "ghost", "title": "幽灵目标"},
                {"op": "sibling", "targetId": "root", "title": "根同级"},
                {"op": "sibling", "targetId": "root", "position": "after", "title": "根同级二"},
                {"op": "child", "targetId": "a", "position": "before", "title": "子节点前置"},
                {"op": "sibling", "targetId": "b", "position": "middle", "title": "非法位置"},
                {"op": "sibling", "targetId": "b", "position": 5, "title": "数字位置"},
                {"op": "child", "targetId": "a", "title": "   "},
                {"op": "child", "targetId": "a", "title": 5},
                {"op": "child", "targetId": "a"},
                {"op": "child", "targetId": "a", "title": "备注非串", "note": 5},
                {"op": "child", "targetId": "a", "title": "标签非组", "tags": "tag"},
                {"op": "child", "targetId": "a", "title": "标签非串", "tags": ["ok", 5]},
            ]
            blocked_expect = [
                "提案必须是 JSON 对象",
                "提案必须是 JSON 对象",
                "提案必须是 JSON 对象",
                "不允许的字段（仅允许 op/targetId/position/title/note/tags）：update",
                "不支持的 op（仅允许 child 或 sibling）：update",
                "不支持的 op（仅允许 child 或 sibling）：delete",
                "不支持的 op（仅允许 child 或 sibling）：move",
                "缺少有效的 targetId",
                "缺少有效的 targetId",
                "目标节点不在本轮知识上下文有效范围内或不存在：ghost",
                "不能为根节点新增同级节点",
                "不能为根节点新增同级节点",
                "子节点提案不支持 position",
                "同级节点的 position 只能是 after 或 before",
                "position 必须是字符串",
                "title 不能为空",
                "title 必须是字符串",
                "title 必须是字符串",
                "note 必须是字符串",
                "tags 必须是字符串数组",
                "tags 必须是字符串数组",
            ]
            n0 = start_proposal(page, "mixed", valid_items + blocked_payloads, cue="混合提案")
            ps = props_state(page)
            cards = ps["cards"]
            check(
                "mixed response keeps exactly the 4 valid proposals as reviewable cards",
                len(cards) == 4 and [c["title"] for c in cards] == ["有效一", "有效二", "有效三", "有效四"] and all(c["status"] == "待审核" for c in cards),
                [(c["title"], c["status"]) for c in cards],
            )
            check(
                "child/sibling operations and positions are rendered per card",
                cards[0]["op"] == "新增子节点" and "追加为目标节点末尾的子节点" in cards[0]["target"]
                and cards[1]["op"] == "新增同级节点" and "放在目标节点之前（新增同级节点）" in cards[1]["target"]
                and cards[2]["op"] == "新增子节点" and "放在目标节点之后（新增同级节点）" in cards[3]["target"]
                and "节点B" in cards[1]["target"] and "节点A" in cards[0]["target"],
                cards,
            )
            check(
                "proposal edits normalize on parse: note trimmed per line, tags de-hashed/de-duped/40-char capped",
                cards[0]["note"] == "第一行\n第二行" and cards[0]["tags"] == "T1, " + "x" * 40 + ", T2" and cards[0]["error"] == "",
                cards[0],
            )
            blocked_join = "\n".join(ps["blocked"])
            missing_reasons = [e for e in blocked_expect if e not in blocked_join]
            check(
                "every illegal proposal is blocked with a specific reason and listed separately",
                len(ps["blocked"]) == len(blocked_payloads) and not missing_reasons and ps["blockedShown"]
                and ps["blockedTitle"] == "已拦截 21 条非法提案（不可审核、不会执行）",
                (len(ps["blocked"]), missing_reasons, ps["blockedTitle"]),
            )
            check(
                "blocked items expose no review inputs or action buttons",
                page.evaluate("() => document.querySelectorAll('#cpProposalBlocked input, #cpProposalBlocked textarea, #cpProposalBlocked button, #cpProposalBlocked select').length") == 0,
            )
            check(
                "review meta/summary reflect valid, pending and blocked counts; next disabled",
                ps["meta"].endswith("可审核 4 条 · 已接受 0 条 · 已拦截 21 条") and ps["nextDisabled"]
                and ps["summary"] == "共 4 条可审核提案 · 已接受 0 · 已拒绝 0 · 待审核 4 · 已拦截 21 条非法提案。请至少接受一条有效提案后再进入最终确认。",
                (ps["meta"], ps["summary"]),
            )
            check("blocked batch leaves the document untouched", data(page) == orig)
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Top-level extra field blocks the whole response.
            start_proposal(page, "topextra", raw=proposal_text([{"op": "child", "targetId": "a", "title": "不应出现"}], top={"delete": ["a"]}))
            ps = props_state(page)
            m = messages(page)[-1]
            check(
                "top-level extra fields block the entire response and show no review cards",
                len(ps["cards"]) == 0 and ps["emptyShown"] and "没有可审核的有效新增节点提案" in ps["emptyText"]
                and len(ps["blocked"]) == 1 and "顶层包含不允许的字段（仅允许 proposals）：delete" in ps["blocked"][0]
                and ps["blockedTitle"] == "已拦截 1 条非法提案（不可审核、不会执行）" and ps["nextDisabled"]
                and ps["summary"].endswith("没有可审核的有效提案，只能放弃本批次。")
                and m["bubble"] == "已拦截 1 条非法提案。没有可审核的有效提案，知识库未修改。",
                (ps, m),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            # Missing proposals array.
            start_proposal(page, "noprops", raw="{}")
            ps = props_state(page)
            check(
                "missing proposals array is blocked with a clear reason",
                len(ps["cards"]) == 0 and ps["emptyShown"] and len(ps["blocked"]) == 1 and "缺少 proposals 数组，响应必须为" in ps["blocked"][0] and ps["nextDisabled"]
                and data(page) == orig,
                ps,
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            # All-invalid batch: review view still explains, next disabled, no confirm.
            start_proposal(page, "allbad", [{"op": "delete", "targetId": "a"}])
            ps = props_state(page)
            page.evaluate("() => document.querySelector('#cpProposalNext').click()")
            page.wait_for_timeout(100)
            st = view_state(page)
            check(
                "all-invalid batch stays in review with empty state, blocked reason, disabled next and no confirm view",
                ps["emptyShown"] and len(ps["cards"]) == 0 and len(ps["blocked"]) == 1 and "不支持的 op（仅允许 child 或 sibling）：delete" in ps["blocked"][0]
                and ps["nextDisabled"] and st["proposal"] and not st["confirm"] and data(page) == orig,
                (ps, st),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            # Out-of-context target (selection = single node 'a' -> c not in ctx.validIds).
            page.evaluate("() => MindCanvas.select('a')")
            page.wait_for_timeout(180)
            start_proposal(page, "oob", [{"op": "child", "targetId": "c", "title": "越界目标"}], cue="越界")
            ps = props_state(page)
            check(
                "a target outside the current context snapshot is blocked (single-node context on a excludes c)",
                len(ps["cards"]) == 0 and len(ps["blocked"]) == 1 and "不在本轮知识上下文有效范围内或不存在：c" in ps["blocked"][0] and ps["nextDisabled"] and data(page) == orig,
                ps["blocked"],
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            orig = load_fixture(page)
            # Raw count cap (30), valid count cap (10), omitted marker.
            many = [{"op": "child", "targetId": "a", "title": f"P{i}"} for i in range(1, 36)]
            start_proposal(page, "limits", many, cue="上限")
            ps = props_state(page)
            m = messages(page)[-1]
            check(
                "only the first 30 raw proposals are processed, valid proposals cap at 10 and extra 5 are reported as omitted",
                len(ps["cards"]) == 10 and [c["title"] for c in ps["cards"]] == [f"P{i}" for i in range(1, 11)]
                and len(ps["blocked"]) == 20 and all("有效提案超过单次上限 10 条，已拦截。" in b for b in ps["blocked"])
                and "P11" not in json.dumps(ps["cards"], ensure_ascii=False)
                and ps["blockedTitle"] == "已拦截 20 条非法提案（不可审核、不会执行）" and ps["nextDisabled"]
                and m["bubble"] == "已生成 10 条待审核提案，已拦截 20 条非法提案，已省略 5 条超出处理上限的提案。请在审核页逐项接受或拒绝；接受不等于执行，最终确认前不会修改知识库。",
                (len(ps["cards"]), len(ps["blocked"]), m["bubble"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Blocked raw is redacted + rendered as text.
            start_proposal(
                page,
                "xssblocked",
                [{"op": "delete", "targetId": "a", "title": '<img src=x onerror="window.__xss=1">', "apiKey": SECRET}],
            )
            ps = props_state(page)
            blocked_dom = page.evaluate(
                """() => ({img: document.querySelectorAll('#cpProposalBlocked img, #cpProposalBlocked script, #cpProposalBlocked b').length,
                    xss: window.__xss ?? null})"""
            )
            check(
                "blocked raw payload is redacted and rendered as literal text (no injected nodes, no key)",
                len(ps["blocked"]) == 1 and "[已隐藏]" in ps["blocked"][0] and SECRET not in "\n".join(ps["blocked"])
                and "不允许的字段（仅允许 op/targetId/position/title/note/tags）：apiKey" in ps["blocked"][0]
                and "<img src=x onerror=" in ps["blocked"][0] and "window.__xss=1" in ps["blocked"][0] and blocked_dom == {"img": 0, "xss": None},
                (ps["blocked"], blocked_dom),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            # Untrusted HTML inside a valid proposal: rendered as text in review + confirm, then stored literally.
            xss_title = '<img src=x onerror="window.__xss=2">'
            xss_note = "<script>window.__xss=3</script>\n**粗体**"
            start_proposal(
                page,
                "xssvalid",
                [{"op": "child", "targetId": "c", "title": xss_title, "note": xss_note, "tags": ["<b>tag</b>"]}],
            )
            ps = props_state(page)
            dom_review = page.evaluate(
                """() => ({bad: document.querySelectorAll('#cpProposalView img, #cpProposalView script, #cpProposalView b').length, xss: window.__xss ?? null})"""
            )
            check(
                "malicious HTML in a proposal title/note/tags is treated as text in the review view",
                len(ps["cards"]) == 1 and ps["cards"][0]["title"] == xss_title and ps["cards"][0]["note"] == xss_note and ps["cards"][0]["tags"] == "<b>tag</b>"
                and dom_review == {"bad": 0, "xss": None} and data(page) == orig,
                (ps["cards"], dom_review),
            )
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(130)
            cs = confirm_state(page)
            dom_confirm = page.evaluate(
                """() => ({bad: document.querySelectorAll('#cpConfirmView img, #cpConfirmView script, #cpConfirmView b').length, xss: window.__xss ?? null})"""
            )
            check(
                "malicious HTML stays literal text in the final confirm view (no DOM injection)",
                len(cs["items"]) == 1 and xss_title in cs["items"][0] and "<script>window.__xss=3</script>" in cs["items"][0]
                and dom_confirm == {"bad": 0, "xss": None} and data(page) == orig,
                (cs["items"], dom_confirm),
            )
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(300)
            after_xss = data(page)
            cnode = find_node(after_xss, "c")
            c_kids = cnode.get("children") or []
            dom_after = page.evaluate(
                """() => ({bad: document.querySelectorAll('#svg img, #svg script, #cpMessages img, #cpMessages script, #cpMessages b').length, xss: window.__xss ?? null})"""
            )
            check(
                "confirmed HTML-like proposal text is stored literally and never creates active DOM/script nodes",
                len(c_kids) == 1 and c_kids[0]["text"] == xss_title and c_kids[0]["note"] == xss_note and c_kids[0]["tags"] == ["<b>tag</b>"]
                and dom_after == {"bad": 0, "xss": None} and len(notices(page)) == 1 and "已写入 1 项新增节点变更" in notices(page)[0],
                (c_kids, dom_after),
            )

            # ------------------------------------------------------------------
            # 3b. Error handling, stop generation, secret non-leakage
            # ------------------------------------------------------------------
            print("\n== 3b. proposal errors, stop generation & secret safety ==")
            orig = load_fixture(page)
            notices_before_3b = len(notices(page))
            enter_proposal_mode(page)
            error_cases = [
                ("errparse", {"kind": "sse", "content": "这不是 JSON 内容"}, ["提案响应解析失败", "未创建审核批次，知识库未修改。"]),
                ("errarray", {"kind": "sse", "content": "[]"}, ["响应必须是 JSON 对象（仅允许 proposals 字段）", "未创建审核批次"]),
                ("errnull", {"kind": "sse", "content": "null"}, ["响应必须是 JSON 对象（仅允许 proposals 字段）"]),
                ("errmalformed", {"kind": "sse", "content": '{"proposals":[{"op":"child"'}, ["提案响应解析失败", "未创建审核批次"]),
                ("err401", {"kind": "http", "status": 401, "payload": {"error": {"message": "invalid api key {AUTH_KEY}", "type": "authentication_error"}}}, ["鉴权失败（HTTP 401）", "[已隐藏]"]),
                ("errnonsse", {"kind": "non-sse", "content": '{"proposals":[]}'}, ["服务未返回 SSE 流"]),
                ("errsse", {"kind": "sse-error", "message": "upstream exploded while using " + SECRET}, ["服务端错误", "upstream exploded", "[已隐藏]"]),
                ("errnodone", {"kind": "nodone", "content": '{"proposals":[]}'}, ["流式响应意外中断：未收到 [DONE] 结束标记"]),
                ("errempty", {"kind": "empty"}, ["服务返回了空响应"]),
            ]
            all_err_ok = True
            for key, spec, expects in error_cases:
                n0 = send_proposal_custom(page, key, spec)
                m = wait_turn(page, n0)
                st = view_state(page)
                orb = poll(lambda: page.evaluate("() => document.querySelector('#copilotOrb').dataset.state"), lambda v: v == "error", f"orb error for {key}", timeout=2.0)
                good = (
                    m["error"] and m["bubble"] == "提案生成失败" and all(e in m["meta"] for e in expects) and SECRET not in m["meta"]
                    and orb == "error" and st["chat"] and not st["proposal"] and not st["confirm"]
                    and st["btnText"] == "退出提案模式" and st["btnPressed"] == "true" and st["hint"] == "提案模式 · 确认后才写入"
                    and data(page) == orig
                )
                if not good:
                    all_err_ok = False
                check(f"proposal error case {key}: error bubble, redacted reason, orb error, no batch, no write", good, (m, st, orb))
            check(
                "HTTP 401 request still used Bearer auth to the configured endpoint",
                last_post().get("authorization") == "Bearer " + SECRET,
                last_post().get("authorization"),
            )
            check(
                "all proposal error turns are rendered as error rows and no batch was created or written",
                page.evaluate("() => document.querySelectorAll('#cpMessages .cp-msg.error').length") == len(error_cases) and len(notices(page)) == notices_before_3b and data(page) == orig
                and view_state(page)["btnText"] == "退出提案模式",
            )

            # User stop during a slow proposal stream.
            n0 = send_proposal_custom(page, "stop", {"kind": "slow", "first": '{"proposals":[{"op":"child",', "second": '"targetId":"a","title":"停止测试"}]}', "wait": 2.2})
            poll(lambda: page.locator("#cpStop").is_visible(), bool, "stop button visible during slow proposal", timeout=4.0)
            page.locator("#cpStop").click()
            m = wait_turn(page, n0)
            st = view_state(page)
            orb = page.evaluate("() => document.querySelector('#copilotOrb').dataset.state")
            check(
                "stopping a proposal stream marks the bubble stopped, keeps proposal mode, creates no batch and writes nothing",
                not m["error"] and m["bubble"].strip() == "已停止生成" and m["meta"] == "已停止生成" and orb == "idle"
                and st["chat"] and not st["proposal"] and st["btnText"] == "退出提案模式" and st["btnPressed"] == "true"
                and data(page) == orig and len(notices(page)) == notices_before_3b,
                (m, st, orb),
            )
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(90)
            check("proposal mode can be exited cleanly after errors and stop", view_state(page)["btnPressed"] == "false" and view_state(page)["hint"] == "只读上下文 · 不修改导图")

            # Secret leakage checks.
            leak = page.evaluate(
                """(secret) => {
                    const d = window.MindCanvas;
                    const exports = {};
                    const run = (name, fn) => { try { exports[name] = String(fn()).includes(secret); } catch (e) { exports[name] = 'ERR:' + e.message; } };
                    run('data', () => JSON.stringify(d.getData()));
                    run('svg', () => d.exportSVG());
                    run('html', () => d.exportHTML());
                    run('markdown', () => d.toMarkdown());
                    run('markdownFull', () => d.toMarkdownFull());
                    run('opml', () => d.toOpml());
                    const sessKeys = [];
                    for (let i = 0; i < sessionStorage.length; i++) { const k = sessionStorage.key(i); if (String(sessionStorage.getItem(k)).includes(secret)) sessKeys.push(k); }
                    const localKeys = [];
                    for (let i = 0; i < localStorage.length; i++) { const k = localStorage.key(i); if (String(localStorage.getItem(k)).includes(secret)) localKeys.push(k); }
                    return {
                        exports, sessKeys, localKeys,
                        bodyText: document.body.innerText.includes(secret),
                        outerHtml: document.documentElement.outerHTML.includes(secret),
                        apiKeyInputAttr: document.querySelector('#cpApiKey').getAttribute('value') || '',
                        config: localStorage.getItem('mindcanvas.copilot.config') || ''
                    };
                }""",
                SECRET,
            )
            check(
                "API key appears only in the dedicated sessionStorage key and never in document, exports, localStorage or DOM",
                leak["sessKeys"] == ["mindcanvas.copilot.key"] and leak["localKeys"] == [] and not leak["bodyText"] and not leak["outerHtml"] and leak["apiKeyInputAttr"] == ""
                and all(v is False for v in leak["exports"].values()) and SECRET not in leak["config"],
                leak,
            )

            # ==================================================================
            # 4. Target-change protection / stale batch latching
            # ==================================================================
            print("\n== 4. target-change protection & stale latching ==")
            orig = load_fixture(page)
            notices_before_4 = len(notices(page))
            start_proposal(page, "stale-title", [{"op": "child", "targetId": "a", "title": "会被阻止的子节点"}])
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check("stale-title setup: confirm view ready before the target changes", view_state(page)["confirm"] and not cs["applyDisabled"] and len(cs["items"]) == 1)
            edit_node_title(page, "a", "节点A 已修改")
            page.wait_for_timeout(200)
            cs = confirm_state(page)
            check(
                "changing the target title while on the confirm page validates live, latches stale and disables apply",
                cs["warnShown"] and "本批次已失效" in cs["warn"] and "目标节点的标题已发生变化" in cs["warn"]
                and cs["applyDisabled"] and cs["meta"].endswith("将写入 0 项新增节点") and cs["emptyShown"] and "没有可写入的变更" in cs["emptyText"],
                cs,
            )
            page.evaluate("() => document.querySelector('#cpConfirmApply').click()")
            page.wait_for_timeout(150)
            d = data(page)
            check(
                "clicking apply on a stale confirm page writes nothing (target edit only, no new child)",
                find_node(d, "a")["text"] == "节点A 已修改" and child_ids(find_node(d, "a")) == ["a1", "a2"] and find_node(d, "a").get("customKeep") == "keep-me",
                (find_node(d, "a"),),
            )
            page.locator("#cpConfirmBack").click()
            page.wait_for_timeout(130)
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "returning to review shows the latched stale card with disabled inputs/actions and reason warning",
                "stale" in c0["cls"] and c0["status"] == "已失效" and c0["disabled"] and all(b["disabled"] for b in c0["buttons"])
                and "目标节点的标题已发生变化" in c0["staleText"] and ps["warnShown"] and "已锁存为失效" in ps["warn"] and ps["nextDisabled"],
                ps,
            )
            undo_once(page)
            page.wait_for_timeout(200)
            d2 = data(page)
            ps2 = props_state(page)
            check(
                "undoing the target edit restores the node title but the stale batch remains latched",
                find_node(d2, "a")["text"] == "节点A" and "stale" in ps2["cards"][0]["cls"] and ps2["warnShown"] and ps2["nextDisabled"],
                (find_node(d2, "a")["text"], ps2["cards"][0]["cls"], ps2["warn"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(130)
            check("cancelling a stale batch restores read-only mode and leaves no notice", view_state(page)["hint"] == "只读上下文 · 不修改导图" and view_state(page)["btnPressed"] == "false" and len(notices(page)) == notices_before_4)

            # Child list changed.
            load_fixture(page)
            start_proposal(page, "stale-childlist", [{"op": "child", "targetId": "a", "title": "子列表变化阻止"}])
            click_prop(page, 0, "accept")
            add_child_via_keyboard(page, "a", "临时子节点")
            ps = props_state(page)
            d = data(page)
            check(
                "adding a child to the target latches stale with the child-list reason and blocks writing",
                "stale" in ps["cards"][0]["cls"] and "目标节点的子节点列表已发生变化" in ps["cards"][0]["staleText"]
                and ps["warnShown"] and "已锁存为失效" in ps["warn"] and ps["nextDisabled"] and len(child_ids(find_node(d, "a"))) == 3,
                (ps["cards"][0], child_ids(find_node(d, "a"))),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Sibling list changed.
            load_fixture(page)
            start_proposal(page, "stale-siblinglist", [{"op": "sibling", "targetId": "b", "position": "after", "title": "同级列表变化阻止"}])
            click_prop(page, 0, "accept")
            add_sibling_via_keyboard(page, "b", "临时同级")
            ps = props_state(page)
            d = data(page)
            check(
                "adding a sibling to the target's parent latches stale with the sibling-list reason",
                "stale" in ps["cards"][0]["cls"] and "目标节点的同级列表已发生变化" in ps["cards"][0]["staleText"] and ps["nextDisabled"]
                and len(child_ids(find_node(d, "root"))) == 4 and child_ids(find_node(d, "root"))[:2] == ["a", "b"],
                (ps["cards"][0], child_ids(find_node(d, "root"))),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Target deleted, then undo must not unlatch.
            load_fixture(page)
            start_proposal(page, "stale-delete", [{"op": "child", "targetId": "c", "title": "目标删除阻止"}])
            click_prop(page, 0, "accept")
            delete_node_via_keyboard(page, "c")
            ps = props_state(page)
            check(
                "deleting the target latches stale with the target-missing reason",
                "stale" in ps["cards"][0]["cls"] and "目标节点已不存在（可能已被删除或撤销）" in ps["cards"][0]["staleText"] and ps["warnShown"] and ps["nextDisabled"],
                ps["cards"][0],
            )
            undo_once(page)
            page.wait_for_timeout(200)
            ps = props_state(page)
            d = data(page)
            check(
                "undoing the target deletion restores node c but the stale batch stays latched",
                find_node(d, "c") is not None and "stale" in ps["cards"][0]["cls"] and "目标节点已不存在" in ps["cards"][0]["staleText"] and ps["nextDisabled"],
                (find_node(d, "c"), ps["cards"][0]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Document replaced / reloaded.
            load_fixture(page)
            start_proposal(page, "stale-epoch", [{"op": "child", "targetId": "a", "title": "文档替换阻止"}, {"op": "sibling", "targetId": "b", "title": "文档替换阻止二"}])
            click_prop(page, 0, "accept")
            page.evaluate("(d) => MindCanvas.load(d)", FIXTURE)
            page.wait_for_timeout(320)
            ps = props_state(page)
            st = view_state(page)
            check(
                "reloading/replacing the document invalidates every item with the epoch reason, keeps review visible and blocks writing",
                st["proposal"] and len(ps["cards"]) == 2 and all("stale" in c["cls"] and c["status"] == "已失效" and c["disabled"] for c in ps["cards"])
                and all("当前文档已重新加载或被替换" in c["staleText"] for c in ps["cards"])
                and ps["warnShown"] and "当前文档已重新加载或被替换" in ps["warn"] and ps["nextDisabled"] and data(page) == orig,
                (ps, st),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Rejected item target change: item-level stale, batch not latched.
            orig = load_fixture(page)
            start_proposal(page, "rejectstale", [{"op": "child", "targetId": "a", "title": "保留可写"}, {"op": "child", "targetId": "c", "title": "被拒绝项"}])
            click_prop(page, 0, "accept")
            click_prop(page, 1, "reject")
            ps = props_state(page)
            check("reject-stale setup: one accepted, one rejected, next enabled", not ps["nextDisabled"] and ps["cards"][0]["status"] == "已接受" and ps["cards"][1]["status"] == "已拒绝", ps)
            edit_node_title(page, "c", "节点C 已改名")
            page.wait_for_timeout(200)
            ps = props_state(page)
            check(
                "editing the target of a rejected proposal marks only that rejected item stale without latching the batch",
                "stale" in ps["cards"][1]["cls"] and ps["cards"][1]["status"] == "已失效" and "目标节点的标题已发生变化" in ps["cards"][1]["staleText"]
                and "stale" not in ps["cards"][0]["cls"] and not ps["warnShown"] and not ps["nextDisabled"] and ps["nextText"] == "下一步：最终确认（1 项）",
                (ps["cards"], ps["warn"], ps["nextText"]),
            )
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check(
                "confirm view keeps only the unaffected accepted item and allows apply",
                view_state(page)["confirm"] and len(cs["items"]) == 1 and "保留可写" in cs["items"][0] and not cs["applyDisabled"] and cs["applyText"] == "确认写入（1 项）"
                and "不执行：1 项已拒绝。" in cs["summary"] and "非法提案已拦截" not in cs["summary"],
                cs,
            )
            notices_before_apply = len(notices(page))
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(320)
            d = data(page)
            a = find_node(d, "a")
            c = find_node(d, "c")
            check(
                "apply writes only the accepted unaffected item; the modified rejected target keeps its edit and gains no child",
                child_ids(a)[:2] == ["a1", "a2"] and len(child_ids(a)) == 3 and a["children"][-1].get("text") == "保留可写"
                and c["text"] == "节点C 已改名" and not (c.get("children") or []) and len(notices(page)) == notices_before_apply + 1 and "已写入 1 项新增节点变更" in notices(page)[-1],
                (child_ids(a), c),
            )

            # Review focus safety: accept/reject never moves focus to the opposite action.
            load_fixture(page)
            start_proposal(page, "focus-two", [
                {"op": "child", "targetId": "a", "title": "焦点子节点一"},
                {"op": "child", "targetId": "b", "title": "焦点子节点二"},
            ])
            click_prop(page, 0, "accept")
            f_accept = active_prop(page)
            check(
                "accepting a proposal moves focus to the next pending accept button rather than reject",
                f_accept["idx"] == "1" and f_accept["act"] == "accept", f_accept,
            )
            click_prop(page, 1, "reject")
            f_reject = active_prop(page)
            check(
                "rejecting the final pending proposal moves focus to the enabled next-step button",
                f_reject["id"] == "cpProposalNext", f_reject,
            )
            click_prop(page, 1, "pending")
            f_restore = active_prop(page)
            click_prop(page, 1, "accept")
            f_last = active_prop(page)
            check(
                "restoring a proposal focuses its accept button and accepting the last pending item focuses next",
                f_restore["idx"] == "1" and f_restore["act"] == "accept" and f_last["id"] == "cpProposalNext",
                (f_restore, f_last),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            start_proposal(page, "focus-reject", [
                {"op": "child", "targetId": "a", "title": "拒绝焦点一"},
                {"op": "child", "targetId": "a", "title": "拒绝焦点二"},
                {"op": "child", "targetId": "a", "title": "拒绝焦点三"},
            ])
            click_prop(page, 0, "reject")
            fr1 = active_prop(page)
            click_prop(page, 1, "reject")
            fr2 = active_prop(page)
            click_prop(page, 2, "reject")
            fr3 = active_prop(page)
            check(
                "rejecting proposals in sequence focuses each next pending accept and finally the restore button",
                fr1["idx"] == "1" and fr1["act"] == "accept" and fr2["idx"] == "2" and fr2["act"] == "accept"
                and fr3["idx"] == "2" and fr3["act"] == "pending",
                (fr1, fr2, fr3),
            )
            click_prop(page, 2, "pending")
            fr4 = active_prop(page)
            click_prop(page, 0, "pending")
            fr5 = active_prop(page)
            check(
                "restoring rejected proposals moves focus to the restored card's accept button",
                fr4["idx"] == "2" and fr4["act"] == "accept" and fr5["idx"] == "0" and fr5["act"] == "accept",
                (fr4, fr5),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            start_proposal(page, "focus-empty-title", [{"op": "child", "targetId": "a", "title": "待清空标题"}])
            fill_prop(page, 0, "title", "")
            click_prop(page, 0, "accept")
            f_empty = active_prop(page)
            ps_empty = props_state(page)
            check(
                "accepting a proposal with an empty title focuses that card's title input and blocks next",
                f_empty["idx"] == "0" and f_empty["field"] == "title" and ps_empty["nextDisabled"] and ps_empty["warnShown"] and "标题为空" in ps_empty["warn"],
                (f_empty, ps_empty["nextDisabled"], ps_empty["warn"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Same-length note edit: live stale redraw without a title or doc-signature change.
            load_fixture(page)
            set_node_note(page, "c", "ABCD")
            d_note = data(page)
            check("inspector note edit stores the baseline same-length note", find_node(d_note, "c").get("note") == "ABCD", find_node(d_note, "c"))
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(120)
            start_proposal(page, "reject-note", [
                {"op": "child", "targetId": "a", "title": "同长备注可写"},
                {"op": "child", "targetId": "c", "title": "同长备注失效"},
            ])
            click_prop(page, 0, "accept")
            click_prop(page, 1, "reject")
            before_note_edit = data(page)
            sig_before = doc_signature(before_note_edit)
            set_node_note(page, "c", "WXYZ")
            after_note_edit = data(page)
            ps = props_state(page)
            check(
                "same-length note edit on a rejected target live-marks only that card stale without latching the batch",
                find_node(after_note_edit, "c").get("note") == "WXYZ" and doc_signature(after_note_edit) == sig_before
                and "stale" in ps["cards"][1]["cls"] and ps["cards"][1]["status"] == "已失效"
                and "目标节点的正文已发生变化" in ps["cards"][1]["staleText"]
                and "stale" not in ps["cards"][0]["cls"] and ps["cards"][0]["status"] == "已接受"
                and not ps["warnShown"] and not ps["nextDisabled"] and ps["nextText"] == "下一步：最终确认（1 项）",
                (doc_signature(after_note_edit) == sig_before, ps["cards"], ps["warn"], ps["nextText"]),
            )
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check(
                "confirm view after same-length note change lists only the unaffected accepted item",
                view_state(page)["confirm"] and len(cs["items"]) == 1 and "同长备注可写" in cs["items"][0]
                and not cs["applyDisabled"] and cs["applyText"] == "确认写入（1 项）", cs,
            )
            notices_before_apply = len(notices(page))
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(320)
            d = data(page)
            c = find_node(d, "c")
            check(
                "apply writes only the unaffected item while the rejected target keeps its edited note and gains no child",
                len(child_ids(find_node(d, "a"))) == 3 and find_node(d, "a")["children"][-1].get("text") == "同长备注可写"
                and c.get("note") == "WXYZ" and not (c.get("children") or [])
                and len(notices(page)) == notices_before_apply + 1 and "已写入 1 项新增节点变更" in notices(page)[-1],
                (child_ids(find_node(d, "a")), c),
            )

            # ==================================================================
            # 5. Final confirmation write, per-item undo / redo, ordering
            # ==================================================================
            print("\n== 5. confirmed write, notice, ordering, independent undo / redo ==")
            orig = load_fixture(page)
            start_proposal(
                page,
                "exec",
                [
                    {"op": "child", "targetId": "a", "title": "AI 子节点一", "note": "  第一行  \r\n第二行\t ", "tags": ["#alpha", "beta", "alpha"]},
                    {"op": "sibling", "targetId": "b", "position": "before", "title": "B 之前的新同级", "note": "同级备注", "tags": ["s1"]},
                    {"op": "child", "targetId": "a", "title": "待拒绝子节点"},
                    {"op": "sibling", "targetId": "c", "title": "待审核同级"},
                    {"op": "delete", "targetId": "a", "title": "非法删除"},
                ],
                cue="写入流程",
            )
            ps = props_state(page)
            check("exec batch setup: 4 reviewable items + 1 blocked", len(ps["cards"]) == 4 and len(ps["blocked"]) == 1 and ps["cards"][0]["title"] == "AI 子节点一", ps)
            fill_prop(page, 0, "title", "用户编辑后的子节点")
            fill_prop(page, 0, "note", "  第一行  \n第二行  ")
            fill_prop(page, 0, "tags", "#alpha, beta、alpha, #gamma")
            fill_prop(page, 1, "note", "同级备注（已编辑）")
            fill_prop(page, 1, "tags", "#s1, s2")
            click_prop(page, 0, "accept")
            click_prop(page, 1, "accept")
            click_prop(page, 2, "reject")
            ps = props_state(page)
            check(
                "review decisions: 2 accepted, 1 rejected, 1 pending, 1 blocked; next ready, document unchanged",
                [c["status"] for c in ps["cards"]] == ["已接受", "已接受", "已拒绝", "待审核"]
                and ps["nextDisabled"] is False and ps["nextText"] == "下一步：最终确认（2 项）"
                and ps["summary"] == "共 4 条可审核提案 · 已接受 2 · 已拒绝 1 · 待审核 1 · 已拦截 1 条非法提案。接受不等于执行；点击下一步核对最终变更清单并再次确认后才会写入。"
                and data(page) == orig,
                (ps["summary"], [c["status"] for c in ps["cards"]]),
            )
            page.screenshot(path=str(ART / "copilot-write-review.png"))

            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(150)
            cs = confirm_state(page)
            check(
                "final confirm list shows exactly the 2 accepted, user-edited items with operation/target/note/tags",
                view_state(page)["confirm"] and cs["meta"].endswith("将写入 2 项新增节点") and len(cs["items"]) == 2
                and "1. 新增子节点" in cs["items"][0] and "新增节点「用户编辑后的子节点」" in cs["items"][0] and "挂在「节点A」下（追加到子节点末尾）" in cs["items"][0]
                and "目标节点：节点A（a）" in cs["items"][0] and "第一行 第二行" in cs["items"][0] and "标签：alpha、beta、gamma" in cs["items"][0]
                and "2. 新增同级节点" in cs["items"][1] and "新增节点「B 之前的新同级」" in cs["items"][1] and "放在「节点B」之前（同级）" in cs["items"][1]
                and "目标节点：节点B（b）" in cs["items"][1] and "同级备注（已编辑）" in cs["items"][1] and "标签：s1、s2" in cs["items"][1]
                and cs["summary"] == "仅以上已接受且通过目标校验的新增节点会在最终确认后写入。不执行：1 项已拒绝、1 项待审核、1 条非法提案已拦截。"
                and cs["applyDisabled"] is False and cs["applyText"] == "确认写入（2 项）",
                cs,
            )
            check("final confirm page lists 2 items while the document is still untouched", data(page) == orig)
            page.screenshot(path=str(ART / "copilot-write-confirm.png"))

            page.locator("#cpConfirmBack").click()
            page.wait_for_timeout(130)
            ps = props_state(page)
            check(
                "returning from confirm to review keeps edits/decisions and still writes nothing",
                view_state(page)["proposal"] and [c["status"] for c in ps["cards"]] == ["已接受", "已接受", "已拒绝", "待审核"]
                and ps["cards"][0]["title"] == "用户编辑后的子节点" and ps["nextText"] == "下一步：最终确认（2 项）" and data(page) == orig,
                ps["cards"],
            )
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(130)

            # Final confirmation executes the write.
            msg_count_before_apply = len(messages(page))
            notices_before_apply = len(notices(page))
            versions_before_apply = page.evaluate(
                "async () => { await MindCanvas.versions.flush(); return (await MindCanvas.versions.list()).length; }"
            )
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(360)
            after = data(page)
            root_children = after["root"]["children"]
            a_node = find_node(after, "a")
            c_node = find_node(after, "c")
            new_before = root_children[1]
            new_child = a_node["children"][-1] if len(a_node["children"]) >= 3 else {}
            check(
                "confirm write inserts the child at the end of a with normalized note/tags and preserves custom fields",
                [c["id"] for c in a_node["children"][:2]] == ["a1", "a2"] and len(a_node["children"]) == 3
                and new_child.get("text") == "用户编辑后的子节点" and new_child.get("note") == "第一行\n第二行" and new_child.get("tags") == ["alpha", "beta", "gamma"]
                and a_node.get("customKeep") == "keep-me" and a_node["text"] == "节点A",
                new_child,
            )
            check(
                "confirm write inserts the sibling before b with note/tags; pending/rejected/blocked proposals are not executed",
                [c["id"] for c in root_children] == ["a", new_before.get("id"), "b", "c"] and len(root_children) == 4
                and new_before.get("text") == "B 之前的新同级" and new_before.get("note") == "同级备注（已编辑）" and new_before.get("tags") == ["s1", "s2"]
                and not (c_node.get("children") or []) and "待审核同级" not in json.dumps(after, ensure_ascii=False) and "待拒绝子节点" not in json.dumps(after, ensure_ascii=False)
                and after.get("relations") == orig.get("relations"),
                (child_ids(after["root"]), c_node),
            )
            st = view_state(page)
            s = state(page)
            ns = notices(page)
            check(
                "after writing: chat view, read-only hints, notice with count, toast, focus/select last created node, dirty",
                st["chat"] and not st["proposal"] and not st["confirm"] and st["btnText"] == "＋ 新增节点提案" and st["btnPressed"] == "false"
                and st["hint"] == "只读上下文 · 不修改导图" and st["toastShown"] and st["toast"] == "已写入 2 项新增节点变更"
                and len(ns) == notices_before_apply + 1 and ns[-1] == "已写入 2 项新增节点变更 · 每项独立进入撤销历史，可单独撤销或重做；未接受的提案未执行。"
                and s["sel"] == new_before["id"] and s["dirty"] is True and s["focusId"] is None and st["emptyHidden"] is True,
                (st, s, ns),
            )
            check(
                "write appends only a system notice, not fake chat message rows",
                len(messages(page)) == msg_count_before_apply and messages(page)[-1]["bubble"].startswith("已生成 4 条待审核提案") and len(notices(page)) == notices_before_apply + 1,
                (len(messages(page)), msg_count_before_apply, [(x["role"], x["bubble"][:20]) for x in messages(page)][-2:]),
            )
            final = data(page)
            wversions = page.evaluate(
                """async () => {
                    await MindCanvas.versions.flush();
                    const list = await MindCanvas.versions.list();
                    const before = list[1] && list[1].source === 'before-copilot-write' ? await MindCanvas.versions.get(list[1].id) : null;
                    const after = list[0] && list[0].source === 'after-copilot-write' ? await MindCanvas.versions.get(list[0].id) : null;
                    return {count: list.length, sources: list.slice(0, 3).map(x => x.source), beforeDoc: before && before.doc, afterDoc: after && after.doc};
                }"""
            )
            check(
                "confirmed add batch records one before/after Copilot snapshot pair without per-item before-edit snapshots",
                wversions["count"] == versions_before_apply + 2
                and wversions["sources"][:2] == ["after-copilot-write", "before-copilot-write"]
                and wversions["beforeDoc"] == orig and wversions["afterDoc"] == final,
                {"before": versions_before_apply, "after": wversions["count"], "sources": wversions["sources"]},
            )

            # Undo / redo the two written items independently.
            undo_once(page)
            u1 = data(page)
            check(
                "first undo removes only the sibling written second; child remains under a and notice/history stays usable",
                [c.get("text") for c in u1["root"]["children"]] == ["节点A", "节点B", "节点C"]
                and [c.get("text") for c in find_node(u1, "a")["children"]] == ["A1", "A2 已有备注", "用户编辑后的子节点"],
                [c.get("text") for c in u1["root"]["children"]],
            )
            redo_once(page)
            r1 = data(page)
            check(
                "first redo restores the sibling in its original before-b position without duplicating the child",
                [c.get("id") for c in r1["root"]["children"]] == ["a", new_before.get("id"), "b", "c"]
                and len(find_node(r1, "a")["children"]) == 3 and r1 == final,
                child_ids(r1["root"]),
            )
            undo_once(page)
            undo_once(page)
            u2 = data(page)
            check(
                "two undos revert both written items independently and restore the original document as clean",
                u2 == orig and state(page)["dirty"] is False,
                (child_ids(u2["root"]), find_node(u2, "a").get("customKeep")),
            )
            redo_once(page)
            redo_once(page)
            check("two redos restore the full confirmed write exactly", data(page) == final and state(page)["dirty"] is True)

            # Same-target ordering + 6-step independent undo/redo.
            orig2 = load_fixture(page)
            notices_before_order = len(notices(page))
            order_props = [
                {"op": "child", "targetId": "a", "title": "子一"},
                {"op": "child", "targetId": "a", "title": "子二"},
                {"op": "sibling", "targetId": "b", "position": "before", "title": "前同级一"},
                {"op": "sibling", "targetId": "b", "position": "before", "title": "前同级二"},
                {"op": "sibling", "targetId": "b", "position": "after", "title": "后同级一"},
                {"op": "sibling", "targetId": "b", "position": "after", "title": "后同级二"},
            ]
            start_proposal(page, "ordering", order_props, cue="同目标排序")
            for i in range(6):
                click_prop(page, i, "accept")
            ps = props_state(page)
            check("ordering batch: all 6 accepted and next ready", len(ps["cards"]) == 6 and all(c["status"] == "已接受" for c in ps["cards"]) and ps["nextText"] == "下一步：最终确认（6 项）" and data(page) == orig2, ps["nextText"])
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(150)
            cs = confirm_state(page)
            check("ordering confirm view lists all 6 items in proposal order", len(cs["items"]) == 6 and cs["applyText"] == "确认写入（6 项）" and [("1. 新增子节点" in cs["items"][0]), ("2. 新增子节点" in cs["items"][1]), ("3. 新增同级节点" in cs["items"][2]), ("6. 新增同级节点" in cs["items"][5])] == [True, True, True, True], cs["items"])
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(420)
            final6 = data(page)
            root6 = find_node(final6, "root")
            a6 = find_node(final6, "a")
            check(
                "same-target child proposals append in order after existing children",
                [c.get("text") for c in a6["children"]] == ["A1", "A2 已有备注", "子一", "子二"] and child_ids(a6)[:2] == ["a1", "a2"],
                [c.get("text") for c in a6["children"]],
            )
            check(
                "same-target sibling before/after groups keep proposal order and bracket the target",
                [c.get("text") for c in root6["children"]] == ["节点A", "前同级一", "前同级二", "节点B", "后同级一", "后同级二", "节点C"],
                [c.get("text") for c in root6["children"]],
            )
            new_nodes = [root6["children"][1], root6["children"][2], root6["children"][4], root6["children"][5], a6["children"][2], a6["children"][3]]
            check(
                "empty note/tags proposals create plain leaf nodes with only id/text keys",
                all(set(n.keys()) == {"id", "text"} for n in new_nodes)
                and [n["text"] for n in new_nodes] == ["前同级一", "前同级二", "后同级一", "后同级二", "子一", "子二"]
                and state(page)["sel"] == root6["children"][5]["id"] and len(notices(page)) == notices_before_order + 1 and "已写入 6 项新增节点变更" in notices(page)[-1],
                (new_nodes, state(page)["sel"]),
            )

            def root_texts(d):
                return [c.get("text") for c in find_node(d, "root")["children"]]

            def a_texts(d):
                return [c.get("text") for c in find_node(d, "a")["children"]]

            undo_steps = [
                (["节点A", "前同级一", "前同级二", "节点B", "后同级一", "节点C"], ["A1", "A2 已有备注", "子一", "子二"]),
                (["节点A", "前同级一", "前同级二", "节点B", "节点C"], ["A1", "A2 已有备注", "子一", "子二"]),
                (["节点A", "前同级一", "节点B", "节点C"], ["A1", "A2 已有备注", "子一", "子二"]),
                (["节点A", "节点B", "节点C"], ["A1", "A2 已有备注", "子一", "子二"]),
                (["节点A", "节点B", "节点C"], ["A1", "A2 已有备注", "子一"]),
                (["节点A", "节点B", "节点C"], ["A1", "A2 已有备注"]),
            ]
            undo_ok = []
            for i, (exp_root, exp_a) in enumerate(undo_steps):
                undo_once(page)
                d = data(page)
                undo_ok.append((root_texts(d) == exp_root and a_texts(d) == exp_a, root_texts(d), a_texts(d)))
            check(
                "six single undos peel back the six proposals one by one in reverse execution order",
                all(x[0] for x in undo_ok) and data(page) == orig2 and state(page)["dirty"] is False,
                undo_ok,
            )
            redo_steps = [
                (["A1", "A2 已有备注", "子一"], ["节点A", "节点B", "节点C"]),
                (["A1", "A2 已有备注", "子一", "子二"], ["节点A", "节点B", "节点C"]),
                (["A1", "A2 已有备注", "子一", "子二"], ["节点A", "前同级一", "节点B", "节点C"]),
                (["A1", "A2 已有备注", "子一", "子二"], ["节点A", "前同级一", "前同级二", "节点B", "节点C"]),
                (["A1", "A2 已有备注", "子一", "子二"], ["节点A", "前同级一", "前同级二", "节点B", "后同级一", "节点C"]),
                (["A1", "A2 已有备注", "子一", "子二"], ["节点A", "前同级一", "前同级二", "节点B", "后同级一", "后同级二", "节点C"]),
            ]
            redo_ok = []
            for exp_a, exp_root in redo_steps:
                redo_once(page)
                d = data(page)
                redo_ok.append((a_texts(d) == exp_a and root_texts(d) == exp_root, root_texts(d), a_texts(d)))
            check(
                "six single redos replay each proposal independently back to the exact final tree",
                all(x[0] for x in redo_ok) and data(page) == final6 and state(page)["dirty"] is True,
                redo_ok,
            )

            # ==================================================================
            # 6. Desktop dark theme & layout bounds (screenshot artifacts)
            # ==================================================================
            print("\n== 6. dark theme & desktop layout bounds ==")
            orig = load_fixture(page)
            start_proposal(
                page,
                "visual",
                [
                    {"op": "child", "targetId": "a", "title": "暗色主题子节点提案", "note": "暗色主题下的正文预览内容", "tags": ["主题", "M3.1"]},
                    {"op": "sibling", "targetId": "b", "position": "before", "title": "暗色主题同级节点提案"},
                ],
                cue="暗色主题",
            )
            click_prop(page, 0, "accept")
            click_prop(page, 1, "accept")
            page.evaluate("() => document.querySelector('[data-act=theme]').click()")
            page.wait_for_timeout(300)
            dark = page.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const rs = getComputedStyle(document.documentElement);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const cs = el => getComputedStyle(el);
                    const panel = q('#copilotPanel'), pv = q('#cpProposalView'), body = q('#cpProposalView .cp-write-body');
                    const list = q('#cpProposalList'), card = q('#cpProposalList .cp-prop-card'), input = q('#cpProposalList .cp-prop-input');
                    const banner = q('#cpProposalBanner'), foot = q('#cpProposalView .cp-write-foot'), next = q('#cpProposalNext'), cancel = q('#cpProposalCancel');
                    return {
                        theme: document.documentElement.dataset.theme,
                        cardVar: rs.getPropertyValue('--card').trim(), bgVar: rs.getPropertyValue('--bg').trim(), textVar: rs.getPropertyValue('--text').trim(),
                        panelBg: cs(panel).backgroundColor, panelColor: cs(panel).color, panel: r(panel), pvHidden: pv.hidden, pv: r(pv), body: r(body), list: r(list), foot: r(foot),
                        next: r(next), cancel: r(cancel), nextDisabled: next.disabled, nextText: next.textContent,
                        cardBg: cs(card).backgroundColor, cardColor: cs(card).color, inputBg: cs(input).backgroundColor, inputColor: cs(input).color,
                        bannerBg: cs(banner).backgroundColor, overlay: cs(pv).backgroundColor,
                        overflow: { panel: panel.scrollWidth - panel.clientWidth, pv: pv.scrollWidth - pv.clientWidth, body: body.scrollWidth - body.clientWidth, list: list.scrollWidth - list.clientWidth, card: card.scrollWidth - card.clientWidth, foot: foot.scrollWidth - foot.clientWidth }
                    };
                }"""
            )
            dvp = {"left": 0, "top": 0, "right": 1400, "bottom": 900}
            check(
                "dark theme variables apply to review cards, inputs and banners without breaking layout",
                dark["theme"] == "dark" and dark["cardVar"] == "#1c202b" and dark["panelBg"] != "rgba(0, 0, 0, 0)" and dark["panelColor"] != dark["panelBg"]
                and dark["cardBg"] != "rgba(0, 0, 0, 0)" and dark["inputBg"] != "rgba(0, 0, 0, 0)" and dark["inputColor"] != dark["inputBg"] and dark["bannerBg"] != "rgba(0, 0, 0, 0)"
                and dark["cardColor"] != dark["cardBg"] and dark["overlay"] == "rgba(0, 0, 0, 0)",
                dark,
            )
            check(
                "dark review view fits inside the panel and desktop viewport with no horizontal overflow",
                not dark["pvHidden"] and inside(dark["panel"], dvp) and inside(dark["pv"], dark["panel"]) and inside(dark["foot"], dark["panel"])
                and inside(dark["next"], dark["panel"]) and inside(dark["cancel"], dark["panel"]) and inside(dark["next"], dvp)
                and not dark["nextDisabled"] and dark["nextText"] == "下一步：最终确认（2 项）"
                and all(v <= 1 for v in dark["overflow"].values()),
                dark,
            )
            page.screenshot(path=str(ART / "copilot-write-review-dark.png"))
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(170)
            dark_confirm = page.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const cs = el => getComputedStyle(el);
                    const panel = q('#copilotPanel'), cv = q('#cpConfirmView'), list = q('#cpConfirmList'), body = q('#cpConfirmView .cp-write-body');
                    const apply = q('#cpConfirmApply'), cancel = q('#cpConfirmCancel');
                    return {hidden: cv.hidden, panel: r(panel), view: r(cv), body: r(body), list: r(list), apply: r(apply), cancel: r(cancel),
                        applyDisabled: apply.disabled, applyText: apply.textContent,
                        itemBg: cs(q('#cpConfirmList .cp-confirm-item')).backgroundColor, itemColor: cs(q('#cpConfirmList .cp-confirm-item')).color,
                        overflow: { view: cv.scrollWidth - cv.clientWidth, body: body.scrollWidth - body.clientWidth, list: list.scrollWidth - list.clientWidth }};
                }"""
            )
            check(
                "dark confirm view fits the panel/viewport with 2 items and an enabled apply button",
                not dark_confirm["hidden"] and dark_confirm["applyText"] == "确认写入（2 项）" and not dark_confirm["applyDisabled"]
                and inside(dark_confirm["panel"], dvp) and inside(dark_confirm["view"], dark_confirm["panel"]) and inside(dark_confirm["apply"], dark_confirm["panel"])
                and inside(dark_confirm["cancel"], dark_confirm["panel"]) and dark_confirm["itemBg"] != "rgba(0, 0, 0, 0)" and dark_confirm["itemColor"] != dark_confirm["itemBg"]
                and all(v <= 1 for v in dark_confirm["overflow"].values()),
                dark_confirm,
            )
            page.evaluate("() => document.querySelector('[data-act=theme]').click()")
            page.wait_for_timeout(260)
            check("theme toggle returns to light for the remaining scenarios", page.evaluate("() => document.documentElement.dataset.theme") == "light")
            page.locator("#cpConfirmCancel").click()
            page.wait_for_timeout(130)
            check("dark-mode confirm cancel leaves document untouched and returns to read-only chat", data(page) == orig and view_state(page)["chat"] and view_state(page)["hint"] == "只读上下文 · 不修改导图")

            # ==================================================================
            # 7. Mobile 390x844 touch layout
            # ==================================================================
            print("\n== 7. mobile 390x844 touch layout ==")
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, offline=False, is_mobile=True, has_touch=True)
            mpage = mctx.new_page()
            attach(mpage, "mobile")
            mpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            mpage.wait_for_timeout(800)
            mvp = {"left": 0, "top": 0, "right": 390, "bottom": 844}
            mpage.locator("#copilotOrb").tap()
            mpage.wait_for_timeout(260)
            mpage.locator("#cpSettingsBtn").tap()
            mpage.wait_for_timeout(150)
            mpage.locator("#cpBaseUrl").fill(base_url)
            mpage.locator("#cpApiKey").fill(SECRET)
            mpage.locator("#cpModel").fill("mock-model")
            mpage.locator("#cpSettingsSave").tap()
            mpage.wait_for_timeout(250)
            mpage.evaluate("(d) => MindCanvas.load(d)", FIXTURE)
            mpage.wait_for_timeout(460)
            mst = view_state(mpage)
            m_chat_geo = mpage.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const panel = q('#copilotPanel'), btn = q('#cpProposalBtn'), foot = q('.cp-compose-foot');
                    return {panel: r(panel), btn: r(btn), foot: r(foot), hint: r(q('#cpFootHint')), vw: innerWidth, vh: innerHeight,
                        docOverflow: document.documentElement.scrollWidth - innerWidth, footOverflow: foot.scrollWidth - foot.clientWidth, panelOverflow: panel.scrollWidth - panel.clientWidth};
                }"""
            )
            check(
                "mobile: panel, proposal toggle and footer fit in the 390x844 viewport in read-only chat view",
                mst["chat"] and mst["hint"] == "只读上下文 · 不修改导图" and mst["settings"] is False
                and inside(m_chat_geo["panel"], mvp) and inside(m_chat_geo["btn"], mvp) and inside(m_chat_geo["foot"], mvp)
                and m_chat_geo["btn"]["right"] <= m_chat_geo["panel"]["right"] + 1 and m_chat_geo["hint"]["right"] <= m_chat_geo["btn"]["left"] + 1
                and m_chat_geo["docOverflow"] <= 1 and m_chat_geo["footOverflow"] <= 1 and m_chat_geo["panelOverflow"] <= 1,
                m_chat_geo,
            )
            mpage.locator("#cpProposalBtn").tap()
            mpage.wait_for_timeout(140)
            mst = view_state(mpage)
            check("mobile: tapping the proposal toggle enters proposal mode", mst["btnPressed"] == "true" and mst["btnText"] == "退出提案模式" and mst["hint"] == "提案模式 · 确认后才写入", mst)

            queue(
                "PROP:mobile",
                {
                    "kind": "sse",
                    "content": proposal_text(
                        [
                            {"op": "child", "targetId": "a", "title": "移动端子节点", "note": "移动端备注", "tags": ["mobile"]},
                            {"op": "sibling", "targetId": "b", "position": "before", "title": "移动端同级"},
                        ]
                    ),
                },
            )
            mpage.locator("#cpInput").fill("PROP:mobile 移动端新增建议")
            mpage.locator("#cpSend").tap()
            poll(lambda: view_state(mpage)["proposal"], bool, "mobile proposal review view", timeout=12.0)
            mpage.wait_for_timeout(140)
            mps = props_state(mpage)
            m_geo = mpage.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const panel = q('#copilotPanel'), view = q('#cpProposalView'), body = q('#cpProposalView .cp-write-body'), foot = q('#cpProposalView .cp-write-foot');
                    const cardEls = [...document.querySelectorAll('#cpProposalList .cp-prop-card')];
                    return {
                        panel: r(panel), view: r(view), body: r(body), foot: r(foot),
                        cards: cardEls.map(r), cardOverflow: cardEls.map(c => c.scrollWidth - c.clientWidth),
                        inputs: [...document.querySelectorAll('#cpProposalList .cp-prop-input')].map(r),
                        btns: [...document.querySelectorAll('#cpProposalList [data-prop-act]')].map(r),
                        next: r(q('#cpProposalNext')), cancel: r(q('#cpProposalCancel')),
                        overflow: {panel: panel.scrollWidth - panel.clientWidth, view: view.scrollWidth - view.clientWidth, body: body.scrollWidth - body.clientWidth, foot: foot.scrollWidth - foot.clientWidth},
                        docOverflow: document.documentElement.scrollWidth - innerWidth, vw: innerWidth, vh: innerHeight,
                        orb: r(q('#copilotOrb')), orbState: q('#copilotOrb').dataset.state
                    };
                }"""
            )
            check(
                "mobile: review cards, inputs and action buttons stay within panel width with no overflow; footer controls stay in viewport",
                len(mps["cards"]) == 2 and [c["status"] for c in mps["cards"]] == ["待审核", "待审核"]
                and mps["nextDisabled"] and mps["nextText"] == "下一步：最终确认"
                and inside(m_geo["panel"], mvp) and inside(m_geo["view"], m_geo["panel"]) and inside(m_geo["foot"], m_geo["panel"])
                and inside(m_geo["next"], mvp) and inside(m_geo["cancel"], mvp) and inside(m_geo["next"], m_geo["panel"]) and inside(m_geo["cancel"], m_geo["panel"])
                and all(inside(c, {"left": m_geo["panel"]["left"], "top": -100000, "right": m_geo["panel"]["right"], "bottom": 100000}) for c in m_geo["cards"])
                and all(inside(c, {"left": m_geo["panel"]["left"], "top": -100000, "right": m_geo["panel"]["right"], "bottom": 100000}) for c in m_geo["inputs"])
                and all(inside(c, {"left": m_geo["panel"]["left"], "top": -100000, "right": m_geo["panel"]["right"], "bottom": 100000}) for c in m_geo["btns"])
                and all(v <= 1 for v in m_geo["overflow"].values()) and all(v <= 1 for v in m_geo["cardOverflow"]) and m_geo["docOverflow"] <= 1,
                (mps, m_geo),
            )
            mpage.locator('#cpProposalList .cp-prop-card[data-prop-idx="0"] [data-prop-act="accept"]').tap()
            mpage.wait_for_timeout(100)
            mpage.locator('#cpProposalList .cp-prop-card[data-prop-idx="1"] [data-prop-act="accept"]').tap()
            mpage.wait_for_timeout(120)
            mps = props_state(mpage)
            check("mobile: tapping accept updates both cards and enables next", [c["status"] for c in mps["cards"]] == ["已接受", "已接受"] and not mps["nextDisabled"] and mps["nextText"] == "下一步：最终确认（2 项）", mps)
            mpage.locator("#cpProposalNext").tap()
            mpage.wait_for_timeout(230)
            mcs = confirm_state(mpage)
            mc_geo = mpage.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const panel = q('#copilotPanel'), view = q('#cpConfirmView'), body = q('#cpConfirmView .cp-write-body'), foot = q('#cpConfirmView .cp-write-foot');
                    const items = [...document.querySelectorAll('#cpConfirmList .cp-confirm-item')];
                    return {
                        panel: r(panel), view: r(view), body: r(body), foot: r(foot), items: items.map(r), itemOverflow: items.map(c => c.scrollWidth - c.clientWidth),
                        apply: r(q('#cpConfirmApply')), cancel: r(q('#cpConfirmCancel')),
                        overflow: {panel: panel.scrollWidth - panel.clientWidth, view: view.scrollWidth - view.clientWidth, body: body.scrollWidth - body.clientWidth, foot: foot.scrollWidth - foot.clientWidth},
                        docOverflow: document.documentElement.scrollWidth - innerWidth, visible: !view.hidden
                    };
                }"""
            )
            check(
                "mobile: confirm view with 2 items fits the panel/viewport; apply and cancel are reachable",
                view_state(mpage)["confirm"] and len(mcs["items"]) == 2 and mcs["applyText"] == "确认写入（2 项）" and not mcs["applyDisabled"]
                and mc_geo["visible"] and inside(mc_geo["panel"], mvp) and inside(mc_geo["view"], mc_geo["panel"]) and inside(mc_geo["foot"], mc_geo["panel"])
                and inside(mc_geo["apply"], mvp) and inside(mc_geo["cancel"], mvp) and inside(mc_geo["apply"], mc_geo["panel"]) and inside(mc_geo["cancel"], mc_geo["panel"])
                and all(inside(c, {"left": mc_geo["panel"]["left"], "top": -100000, "right": mc_geo["panel"]["right"], "bottom": 100000}) for c in mc_geo["items"])
                and all(v <= 1 for v in mc_geo["overflow"].values()) and all(v <= 1 for v in mc_geo["itemOverflow"]) and mc_geo["docOverflow"] <= 1,
                (mcs, mc_geo),
            )
            mpage.screenshot(path=str(ART / "copilot-write-mobile.png"))
            mpage.locator("#cpConfirmApply").tap()
            mpage.wait_for_timeout(460)
            md = data(mpage)
            mst = view_state(mpage)
            ms = state(mpage)
            mnotices = notices(mpage)
            check(
                "mobile: tapping apply writes both nodes, shows notice/toast and returns to read-only chat",
                [c.get("text") for c in find_node(md, "root")["children"]] == ["节点A", "移动端同级", "节点B", "节点C"]
                and [c.get("text") for c in find_node(md, "a")["children"]] == ["A1", "A2 已有备注", "移动端子节点"]
                and find_node(md, "a")["children"][-1].get("note") == "移动端备注" and find_node(md, "a")["children"][-1].get("tags") == ["mobile"]
                and mst["chat"] and not mst["proposal"] and not mst["confirm"] and mst["hint"] == "只读上下文 · 不修改导图" and mst["btnText"] == "＋ 新增节点提案" and mst["btnPressed"] == "false"
                and mst["toastShown"] and mst["toast"] == "已写入 2 项新增节点变更" and len(mnotices) == 1 and "已写入 2 项新增节点变更" in mnotices[0]
                and ms["sel"] == find_node(md, "root")["children"][1]["id"] and ms["dirty"] is True,
                (mst, ms, mnotices),
            )
            m_after = mpage.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const panel = q('#copilotPanel');
                    return {panel: r(panel), docOverflow: document.documentElement.scrollWidth - innerWidth, panelOverflow: panel.scrollWidth - panel.clientWidth, orb: r(q('#copilotOrb'))};
                }"""
            )
            check("mobile: after writing, panel/orb remain inside the viewport with no page overflow", inside(m_after["panel"], mvp) and inside(m_after["orb"], mvp) and m_after["docOverflow"] <= 1 and m_after["panelOverflow"] <= 1, m_after)
            secret_m = mpage.evaluate("(secret) => [JSON.stringify(MindCanvas.getData()).includes(secret), document.body.innerText.includes(secret), JSON.stringify(localStorage).includes(secret)]", SECRET)
            check("mobile: API key never leaks into document/localStorage/DOM", secret_m == [False, False, False], secret_m)
            mctx.close()
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Global logs / errors / secret checks
    # ------------------------------------------------------------------
    serious_errors = [e for e in page_errors if "favicon" not in e.lower()]
    secret_logs = [(tag, typ, text) for tag, typ, text in console_logs if SECRET in text]
    network_console = [c for c in console_logs if c[1] == "error" and "Failed to load resource" not in c[2]]
    check("no uncaught page errors across all proposal scenarios", not serious_errors, serious_errors[:3])
    check("API key never appears in console output", not secret_logs, secret_logs[:3])
    check("no unexpected console errors besides expected mock HTTP failures", not network_console, network_console[:3])

    print("\n" + "=" * 70)
    failed = [c for c in checks if not c[1]]
    if failed:
        print("FAILED CHECKS:")
        for name, _ok, detail in failed:
            print(f"  - {name}  [{detail}]")
    print(f"COPILOT WRITE RESULT: {len(checks) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
