#!/usr/bin/env python3
"""Browser acceptance tests for the MindCanvas Knowledge Copilot (Phase 2).

Runs the real single-file ``mindcanvas.html`` in headless Chrome/Edge and
verifies the read-only knowledge-context engine:

* automatic context modes (single / multi / full), explicit chapter-branch mode,
  and branch fallback when the selected branch disappears or does not exist;
* context built from the real document tree + ``relations`` only (node IDs,
  parents, titles, notes, tags, relations; never coordinates/layout/fold state),
  document-order serialization, no mutation of the source document;
* transparent source bar + in-panel context preview (summary, mode switching,
  node/relation list, warnings, raw context) before sending;
* structured answers (【知识库依据】/【模型补充】/【推测与建议】 + markdown variants),
  verifiable ``[[nodeId]]`` citations, non-clickable invalid citations, stale
  citation invalidation after the document changes;
* clicking a valid citation locates/selects a collapsed target node;
* context budget truncation (fair note allocation, omitted notes, dropped nodes,
  preview list cap), empty knowledge base, relations-only content and abnormal
  citation/safety cases;
* mock OpenAI-compatible SSE payload checks (fresh system context per request,
  context never stored in history), API-key leak checks, dark theme and mobile
  layout.

No real external model API is used: all model replies come from the local mock
SSE server in this script, so this is front-end/logic acceptance, not a real
model end-to-end test.

Usage:
    python -X utf8 tests/copilot_context.py
    python -X utf8 tests/copilot_context.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/copilot_context.py
"""
from __future__ import annotations

import argparse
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
SECRET = "sk-copilot-secret-1234567890"
BUDGET = 28000

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------
RICH = {
    "meta": {"title": "知识上下文测试库"},
    "layout": "right",
    "root": {
        "id": "root",
        "text": "根节点：知识上下文测试",
        "note": "根节点正文：这是根节点的详细说明，用于验证祖先节点在单节点模式下只提供标题。",
        "children": [
            {
                "id": "a",
                "text": "章节 A：指标与告警",
                "note": "章节 A 的正文：黄金信号与 SLO 错误预算，包含重要论点 ALPHA。",
                "tags": ["指标", "SLI"],
                "customField": {"keep": True},
                "children": [
                    {
                        "id": "a1",
                        "text": "小节 A1：黄金信号",
                        "note": "小节 A1 的正文：延迟、流量、错误与饱和度，标记 A1-NOTE。",
                        "tags": ["信号"],
                        "children": [
                            {
                                "id": "a1i",
                                "text": "要点 A1.1：延迟指标",
                                "note": "要点 A1.1 的正文：分位数不能直接求平均，标记 A1I-NOTE。",
                            }
                        ],
                    },
                    {
                        "id": "a2",
                        "text": "小节 A2：告警分级",
                        "note": "小节 A2 的正文：P1、P2、P3 分级与升级路径，标记 A2-NOTE。",
                    },
                ],
            },
            {
                "id": "b",
                "text": "章节 B：日志与采集",
                "note": "章节 B 的正文：结构化日志与缓冲背压，包含重要论点 BETA。",
                "tags": ["日志"],
                "children": [
                    {
                        "id": "b1",
                        "text": "小节 B1：采集管道",
                        "note": "小节 B1 的正文：采集管道清单，标记 B1-NOTE。",
                    }
                ],
            },
            {
                "id": "c",
                "text": "章节 C：排障与复盘",
                "note": "章节 C 的正文：从告警到复盘，包含 GAMMA。",
                "children": [],
            },
        ],
    },
    "relations": [
        {"id": "rel-ab", "from": "a", "to": "b1", "label": "指标联动日志"},
        {"id": "rel-a1-c", "from": "a1", "to": "c", "label": "告警触发排障"},
        {"id": "rel-b-b1", "from": "b", "to": "b1", "label": "包含"},
        {"id": "rel-ghost", "from": "a", "to": "missing-node", "label": "悬空关联"},
    ],
}

RICH_B = {
    "meta": {"title": "回退测试库"},
    "layout": "right",
    "root": {
        "id": "root",
        "text": "回退根节点",
        "note": "回退根节点正文",
        "children": [
            {
                "id": "x",
                "text": "节点 X",
                "note": "节点 X 正文 X-NOTE",
                "children": [{"id": "x1", "text": "节点 X1", "note": "节点 X1 正文 X1-NOTE"}],
            },
            {"id": "y", "text": "节点 Y", "note": "节点 Y 正文 Y-NOTE"},
        ],
    },
    "relations": [{"id": "rel-xy", "from": "x", "to": "y", "label": "对照"}],
}

EMPTY = {"meta": {"title": "空知识库"}, "root": {"id": "root", "text": "", "note": "", "children": []}, "relations": []}

SINGLE_ROOT = {
    "meta": {"title": "单根节点"},
    "root": {"id": "root", "text": "唯一根节点", "note": "唯一根节点正文", "children": []},
    "relations": [],
}

REL_ONLY = {
    "meta": {"title": "仅关联内容"},
    "root": {
        "id": "root",
        "text": "",
        "note": "",
        "children": [
            {"id": "p", "text": "", "note": "", "children": []},
            {"id": "q", "text": "", "note": "", "children": []},
        ],
    },
    "relations": [{"id": "rel-pq", "from": "p", "to": "q", "label": "空标题关联"}],
}

SAFE_X = {
    "meta": {"title": "转义测试"},
    "root": {
        "id": "x",
        "text": "安全节点 <b>加粗</b>",
        "note": "备注 <script>window.__xss=3</script>",
        "children": [],
    },
}


def long_notes_fixture() -> dict:
    kids = [{"id": "short", "text": "短正文节点", "note": "SHORT-NOTE-完整保留"}]
    for i in range(1, 8):
        kids.append({"id": f"n{i}", "text": f"长正文节点 {i}", "note": f"N{i}-" + "测" * 5000})
    return {
        "meta": {"title": "长正文预算测试"},
        "root": {"id": "root", "text": "预算测试根节点", "note": "", "children": kids},
        "relations": [],
    }


def many_notes_fixture() -> dict:
    kids = [
        {"id": f"m{i}", "text": f"条目 {i}", "note": f"M{i}-" + "注" * 800}
        for i in range(1, 231)
    ]
    return {
        "meta": {"title": "多节点预算测试"},
        "root": {"id": "root", "text": "多节点根", "note": "", "children": kids},
        "relations": [],
    }


def huge_tree_fixture() -> dict:
    kids = [
        {"id": f"h{i}", "text": (f"H{i}-" + "题" * 240)[:240], "children": []}
        for i in range(1, 221)
    ]
    return {
        "meta": {"title": "结构超预算测试"},
        "root": {"id": "root", "text": "结构超预算根节点", "note": "", "children": kids},
        "relations": [],
    }


# ---------------------------------------------------------------------------
# Local mock OpenAI-compatible SSE server
# ---------------------------------------------------------------------------
def start_mock_server():
    state = {"requests": [], "lock": threading.Lock(), "replies": []}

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

        def _send_json(self, status, payload):
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self._cors()
            self.end_headers()
            self.wfile.write(raw)
            self.wfile.flush()

        def _chunk(self, data: bytes):
            self.wfile.write(("%X\r\n" % len(data)).encode("ascii") + data + b"\r\n")
            self.wfile.flush()

        def _end_chunks(self):
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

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
            rec = {
                "method": "POST",
                "path": self.path,
                "authorization": self.headers.get("Authorization", ""),
                "content_type": self.headers.get("Content-Type", ""),
                "body": body,
            }
            self._record(rec)
            if not self.path.split("?", 1)[0].endswith("/chat/completions"):
                self._send_json(404, {"error": {"message": "not found"}})
                return

            with state["lock"]:
                reply = state["replies"].pop(0) if state["replies"] else (
                    "【知识库依据】\n默认回复，没有引用。\n【模型补充】\n无\n【推测与建议】\n无"
                )
            # Stream the reply as SSE data chunks, slicing raw UTF-8 bytes across
            # multi-byte character boundaries to exercise incremental decoding.
            pieces = [reply[: len(reply) // 2], reply[len(reply) // 2 :]]
            wire = b""
            for piece in pieces:
                if piece:
                    obj = {"choices": [{"delta": {"content": piece}}]}
                    wire += ("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8")
            wire += b"data: [DONE]\n\n"

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self._cors()
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for i in range(0, len(wire), 97):
                    self._chunk(wire[i : i + 97])
                    time.sleep(0.004)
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


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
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


def raw_blocks(raw: str):
    m = re.search(r"\[节点\]\n(.*?)\n\n\[关联线\]", raw, re.S)
    assert m, "node section not found in context"
    section = m.group(1)
    order, blocks = [], {}
    if section.strip() == "（无）":
        return order, blocks
    for part in re.split(r"(?m)^(?=- id=)", section):
        part = part.strip("\n")
        if not part:
            continue
        first = part.split("\n", 1)[0]
        mm = re.match(r"- id=(\S+) \| parent=(\S+) \| role=(\w+) \| title=", first)
        assert mm, first
        nid = mm.group(1)
        order.append(nid)
        blocks[nid] = part
    return order, blocks


def raw_header(raw: str, prefix: str) -> str:
    for line in raw.split("\n"):
        if line.startswith(prefix):
            return line
    return ""


def raw_ids(raw: str) -> list[str]:
    return re.findall(r"(?m)^- id=(\S+) \|", raw)


def raw_relation_lines(raw: str) -> list[str]:
    m = re.search(r"\[关联线\]\n(.*?)\n\n\[引用限制\]", raw, re.S)
    if not m:
        return []
    return [ln for ln in m.group(1).split("\n") if ln.startswith("- rel=")]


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
    base_url = f"http://127.0.0.1:{server.server_port}/v1"

    checks: list[tuple[str, bool, str]] = []
    page_errors: list[str] = []
    console_logs: list[tuple[str, str, str]] = []

    def check(name: str, cond: bool, detail: object = "") -> None:
        checks.append((name, bool(cond), str(detail)))
        print(("  ok    " if cond else "  FAIL  ") + name + (f"  [{str(detail)[:700]}]" if detail and not cond else ""))

    def attach(page, tag: str) -> None:
        page.on("pageerror", lambda e, tag=tag: page_errors.append(f"{tag}: {e}"))
        page.on("console", lambda m, tag=tag: console_logs.append((tag, m.type, m.text)))

    def post_requests() -> list[dict]:
        with server_state["lock"]:
            return [r for r in server_state["requests"] if r.get("method") == "POST"]

    def req_count() -> int:
        return len(post_requests())

    def last_body() -> dict:
        posts = post_requests()
        return (posts[-1].get("body") if posts else None) or {}

    def queue_reply(content: str) -> None:
        with server_state["lock"]:
            server_state["replies"].append(content)

    def poll(fn, pred, desc: str, timeout: float = 10.0, interval: float = 0.05):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            last = fn()
            if pred(last):
                return last
            time.sleep(interval)
        raise AssertionError(f"timeout waiting for {desc}; last={last!r}")

    def wait_idle(page, timeout: float = 10.0) -> None:
        poll(lambda: page.locator("#cpStop").is_hidden(), bool, "generation idle", timeout=timeout)

    def ctx_state(page) -> dict:
        return page.evaluate(
            """() => {
                const q = s => document.querySelector(s);
                const rawWrap = q('#cpPreviewRawWrap');
                const body = q('#cpContextView .cp-ctx-body');
                const panel = q('#copilotPanel');
                const panelR = panel ? panel.getBoundingClientRect() : null;
                const viewR = q('#cpContextView') ? q('#cpContextView').getBoundingClientRect() : null;
                return {
                    panelHidden: q('#copilotPanel').hidden,
                    chatHidden: q('#cpChatView').hidden,
                    settingsHidden: q('#cpSettingsView').hidden,
                    contextHidden: q('#cpContextView').hidden,
                    summary: q('#cpCtxSummary').innerText,
                    live: q('#cpCtxLive').innerText,
                    title: q('#cpPreviewTitle').innerText,
                    counts: q('#cpPreviewCounts').innerText,
                    warnHidden: q('#cpPreviewWarn').hidden,
                    warn: q('#cpPreviewWarn').innerText,
                    rawMeta: q('#cpCtxRawMeta').innerText,
                    raw: q('#cpPreviewRaw').textContent,
                    rawOpen: rawWrap.open,
                    autoChecked: q('#cpCtxModeAuto').checked,
                    branchChecked: q('#cpCtxModeBranch').checked,
                    autoDesc: q('#cpCtxAutoDesc').innerText,
                    branchHidden: q('#cpBranchRow').hidden,
                    branchValue: q('#cpBranchSelect').value,
                    branchOptions: [...q('#cpBranchSelect').options].map(o => ({value: o.value, label: o.textContent})),
                    items: [...document.querySelectorAll('#cpPreviewList .cp-pv-item')].map(el => ({
                        id: el.dataset.nodeId,
                        title: el.querySelector('.cp-pv-title')?.textContent || '',
                        role: el.querySelector('.cp-pv-role')?.textContent || '',
                        note: el.querySelector('.cp-pv-note')?.textContent || '',
                        cls: el.className,
                    })),
                    more: q('#cpPreviewList .cp-pv-more')?.textContent || '',
                    emptyItems: document.querySelectorAll('#cpPreviewList .cp-pv-empty').length,
                    relsHidden: q('#cpPreviewRels').hidden,
                    rels: q('#cpPreviewRels').innerText,
                    relRows: [...document.querySelectorAll('#cpPreviewRels .cp-pv-rel')].map(e => e.innerText),
                    active: document.activeElement ? document.activeElement.id : '',
                    bodyScroll: body ? {scrollHeight: body.scrollHeight, clientHeight: body.clientHeight, scrollTop: body.scrollTop} : null,
                    panelRect: panelR ? {left: panelR.left, top: panelR.top, right: panelR.right, bottom: panelR.bottom, width: panelR.width, height: panelR.height} : null,
                    viewRect: viewR ? {left: viewR.left, top: viewR.top, right: viewR.right, bottom: viewR.bottom, width: viewR.width, height: viewR.height} : null,
                    winW: window.innerWidth, winH: window.innerHeight,
                };
            }"""
        )

    def chat_state(page) -> list[dict]:
        return page.evaluate(
            """() => [...document.querySelectorAll('#cpMessages .cp-msg')].map(row => {
                const bubble = row.querySelector('.cp-bubble');
                const meta = row.querySelector('.cp-msg-meta');
                return {
                    role: row.classList.contains('user') ? 'user' : 'assistant',
                    error: row.classList.contains('error'),
                    rich: bubble.classList.contains('rich'),
                    bubble: bubble.innerText,
                    bubbleHtml: bubble.innerHTML,
                    meta: meta && !meta.hidden ? meta.innerText : '',
                    metaHidden: !meta || meta.hidden,
                    typing: !!row.querySelector('.cp-typing'),
                    preamble: [...row.querySelectorAll('.cp-ans-preamble')].map(e => e.innerText).join('\\n'),
                    sections: [...row.querySelectorAll('.cp-ans-sec')].map(s => ({
                        cls: s.className,
                        head: s.querySelector('.cp-sec-head')?.innerText || '',
                        body: s.querySelector('.cp-sec-body')?.innerText || ''
                    })),
                    cites: [...row.querySelectorAll('.cp-cite')].map(b => ({
                        id: b.dataset.nodeId, tag: b.tagName, text: b.innerText,
                        aria: b.getAttribute('aria-label') || '', title: b.title
                    })),
                    invalids: [...row.querySelectorAll('.cp-cite-invalid')].map(s => ({
                        id: s.dataset.invalidId, tag: s.tagName, text: s.innerText, title: s.title
                    })),
                    mediaCount: row.querySelectorAll('img,script').length,
                };
            })"""
        )

    def state(page) -> dict:
        return page.evaluate("() => MindCanvas.getState()")

    def data(page) -> dict:
        return page.evaluate("() => MindCanvas.getData()")

    def expected_ids(page) -> list[str]:
        return page.evaluate(
            """() => { const out = []; (function w(n){ out.push(n.id); (n.children || []).forEach(w); })(MindCanvas.getData().root); return out; }"""
        )

    def load_doc(page, doc, wait: int = 500) -> None:
        page.evaluate("(d) => MindCanvas.load(d)", doc)
        page.wait_for_timeout(wait)

    def ensure_chat(page) -> None:
        if page.locator("#cpSettingsView").is_visible():
            page.locator("#cpSettingsCancel").click()
            page.wait_for_timeout(120)
        if page.locator("#cpContextView").is_visible():
            page.locator("#cpContextBack").click()
            page.wait_for_timeout(120)
        if page.locator("#copilotPanel").is_hidden():
            page.locator("#copilotOrb").click()
            page.wait_for_timeout(180)

    def open_ctx(page, via: str = "preview") -> None:
        ensure_chat(page)
        page.locator("#cpCtxPreviewBtn" if via == "preview" else "#cpContextMain").click()
        page.wait_for_timeout(160)

    def back_to_chat(page) -> None:
        if page.locator("#cpContextView").is_visible():
            page.locator("#cpContextBack").click()
            page.wait_for_timeout(140)

    def configure(page, base: str, key: str, model: str) -> None:
        ensure_chat(page)
        if page.locator("#cpSettingsView").is_hidden():
            page.locator("#cpSettingsBtn").click()
            page.wait_for_timeout(100)
        page.locator("#cpBaseUrl").fill(base)
        page.locator("#cpApiKey").fill(key)
        page.locator("#cpModel").fill(model)
        page.locator("#cpSettingsSave").click()
        page.wait_for_timeout(200)

    def send_message(page, text: str) -> None:
        page.locator("#cpInput").fill(text)
        page.locator("#cpInput").press("Enter")

    def wait_reply(page, prev_count: int, timeout: float = 12.0) -> dict:
        poll(lambda: len(chat_state(page)), lambda n: n >= prev_count + 2, "new chat turn", timeout=timeout)
        wait_idle(page, timeout=timeout)
        page.wait_for_timeout(60)
        return chat_state(page)[-1]

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)

            # ==================================================================
            # 1. Default document: full-KB context, source bar, preview, no mutation
            # ==================================================================
            print("== default document: full knowledge-base context & preview ==")
            ctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=False)
            page = ctx.new_page()
            attach(page, "desktop")
            page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            page.wait_for_timeout(800)

            baseline = page.evaluate(
                """() => ({
                    data: MindCanvas.getData(), state: MindCanvas.getState(),
                    html: MindCanvas.exportHTML(), svg: MindCanvas.exportSVG(),
                    md: MindCanvas.toMarkdown(), mdFull: MindCanvas.toMarkdownFull(), opml: MindCanvas.toOpml()
                })"""
            )
            check("default document starts with 40 nodes, no selection and no dirty flag", baseline["state"]["nodes"] == 40 and baseline["state"]["sel"] is None and baseline["state"]["dirty"] is False, baseline["state"])

            ensure_chat(page)
            bar0 = page.evaluate(
                """() => {
                    const bar = document.querySelector('#cpContextBar'), panel = document.querySelector('#copilotPanel');
                    const chat = document.querySelector('#cpChatView'), msgs = document.querySelector('#cpMessages');
                    const b = bar.getBoundingClientRect(), p = panel.getBoundingClientRect(), c = chat.getBoundingClientRect(), m = msgs.getBoundingClientRect();
                    return {
                        visible: !!bar.offsetParent && !bar.hidden, summary: document.querySelector('#cpCtxSummary').innerText,
                        label: document.querySelector('#cpContextBar small').innerText,
                        footer: document.querySelector('.cp-compose-foot').innerText,
                        emptyText: document.querySelector('#cpEmptyText').innerText,
                        insidePanel: b.left >= p.left - 1 && b.right <= p.right + 1 && b.top >= p.top - 1 && b.bottom <= p.bottom + 1,
                        aboveMessages: b.bottom <= m.top + 1 && b.top >= c.top - 1,
                        block: getComputedStyle(bar).display,
                    };
                }"""
            )
            check("context source bar is visible under the panel header and above messages", bar0["visible"] and bar0["insidePanel"] and bar0["aboveMessages"] and bar0["block"] == "flex", bar0)
            check("source bar labels the context as read-only and summarizes the full KB", "只读" in bar0["label"] and "只读上下文" in bar0["footer"] and "不修改导图" in bar0["footer"] and re.match(r"^全知识库 · 40 节点 · 5 条关联 · \d+ 字符$", bar0["summary"]) is not None and "不会修改导图" in bar0["emptyText"] and "知识上下文" in bar0["emptyText"], bar0)

            open_ctx(page, "preview")
            st = ctx_state(page)
            check("preview button opens the in-panel context view with auto mode selected", (not st["contextHidden"]) and st["chatHidden"] and st["settingsHidden"] and st["autoChecked"] and (not st["branchChecked"]) and st["branchHidden"] and "当前：全知识库" in st["autoDesc"], st)
            check("context view stays inside the Copilot panel", st["viewRect"]["left"] >= st["panelRect"]["left"] - 1 and st["viewRect"]["right"] <= st["panelRect"]["right"] + 1 and st["viewRect"]["top"] >= st["panelRect"]["top"] - 1 and st["viewRect"]["bottom"] <= st["panelRect"]["bottom"] + 1, (st["viewRect"], st["panelRect"]))
            check("full-KB live summary and counts describe scope before sending", "整个知识库的全部 40 个节点" in st["live"] and "5 条关联线" in st["live"] and re.match(r"^节点 40/40 · 关联 5/5 · \d+/28000 字符$", st["counts"]) is not None and st["title"] == "上下文预览 · 全知识库" and st["warnHidden"], st)

            exp_default = expected_ids(page)
            full_items = st["items"]
            chars_full = int(re.search(r"(\d+)/28000", st["counts"]).group(1))
            check("full-KB preview lists every node in document order with full-note status", len(full_items) == 40 and [it["id"] for it in full_items] == exp_default and all(it["cls"] == "cp-pv-item role-node" and it["role"] == "全量" and it["note"].startswith("正文完整发送 · ") for it in full_items) and full_items[0]["id"] == "root" and "可观测性工程实践" in full_items[0]["title"], (len(full_items), full_items[:2], full_items[-1:]))
            check("full-KB preview renders all 5 relation rows for the default doc", (not st["relsHidden"]) and "关联线（5）" in st["rels"] and len(st["relRows"]) == 5 and "「采样策略依赖 Trace 结构」" in st["rels"] and "s1-p3 → s4-1" in st["rels"] and "仪表盘呈现 SLO 与错误预算" in st["rels"], st["rels"])

            raw = st["raw"]
            blocks_order, blocks = raw_blocks(raw)
            check("raw context header declares full-KB mode, doc title, scope, counts and notes", raw.startswith("[知识上下文]\n模式：全知识库\n") and "文档标题：可观测性工程实践：指标、日志、链路与 SLO" in raw and "范围：全知识库（全部节点与正文）" in raw and "节点：40 个（文档共 40 个）" in raw and "关联线：5 条（文档共 5 条）" in raw and "正文：完整提供 40 个节点的正文" in raw and "不包含画布坐标、布局模式或折叠状态" in raw, raw[:500])
            check("raw context preserves real node IDs, parent links, depth, notes and tags", blocks_order == exp_default and len(blocks_order) == 40 and raw.find("- id=root | parent=null | role=node | title=可观测性工程实践：指标、日志、链路与 SLO") >= 0 and raw.find("- id=s1 | parent=root | role=node | title=§1 概览：从监控到可观测性 | tags=概览、监控") >= 0 and "- id=s3-e1 | parent=s3-1 | role=node | title=① 时间戳与时钟同步" in raw and "  note: " in blocks["root"] and "文档定位：" in blocks["root"] and "从被动监控走向主动探索" in blocks["s1"] and "tags=概览、监控" in blocks["s1"], raw[:900])
            check("raw context ends with all 5 relation lines and the citation restriction", raw_relation_lines(raw) == [
                "- rel=rel-sampling | from=s1-p3 -> to=s4-1 | label=采样策略依赖 Trace 结构",
                "- rel=rel-golden-span | from=s2-2 -> to=s4-4 | label=黄金信号下钻依赖 Span 属性",
                "- rel=rel-retry-trace | from=s3-e3 -> to=s4-2 | label=异步重试需透传 Trace Context",
                "- rel=rel-burn-runbook | from=s5-2 -> to=s7-2 | label=燃烧率告警触发应急流程",
                "- rel=rel-dashboard-slo | from=s8 -> to=s5-1 | label=仪表盘呈现 SLO 与错误预算",
            ] and raw.rstrip().endswith("只能引用 [节点] 中列出的 id；不要编造节点或引用未列出的 nodeId。") and raw.count("[知识上下文]") == 1 and raw.count("- id=") == 40, raw[-700:])
            check("raw context excludes layout/coordinates/fold state and fits the budget", len(raw) == chars_full and len(raw) <= BUDGET and all(tok not in raw for tok in ("mindmap", "timeline", "fishbone", "layout=", "side=", "x=", "y=", "collapsed", "isExpanded")), {"len": len(raw), "chars_full": chars_full})
            check("preview and line counts match the serialized context exactly", chars_full == len(raw) and st["rawMeta"].startswith(f"上下文原文 {len(raw)} / 28000 字符 · 节点 40 · 关联 5"), st["rawMeta"])

            page.screenshot(path=str(ART / "copilot-context-full.png"))
            st["rawOpen"] = page.evaluate("() => document.querySelector('#cpPreviewRawWrap').open")
            check("raw context details starts collapsed so the preview card stays readable", st["rawOpen"] is False, st["rawOpen"])
            page.locator("#cpPreviewRawWrap summary").click()
            page.wait_for_timeout(120)
            raw_open_state = page.evaluate(
                """() => { const wrap = document.querySelector('#cpPreviewRawWrap'), pre = document.querySelector('#cpPreviewRaw');
                    const r = pre.getBoundingClientRect(); return {open: wrap.open, visible: r.width > 0 && r.height > 0, text: pre.textContent}; }"""
            )
            check("expanding raw disclosure shows the exact serialized context", raw_open_state["open"] and raw_open_state["visible"] and raw_open_state["text"] == raw, (raw_open_state["open"], raw_open_state["visible"], len(raw_open_state["text"])))
            page.locator("#cpPreviewRawWrap summary").click()
            page.wait_for_timeout(80)

            after_preview = page.evaluate("() => ({data: MindCanvas.getData(), state: MindCanvas.getState()})")
            check("building/previewing context never mutates document data, selection or dirty state", after_preview["data"] == baseline["data"] and after_preview["state"]["dirty"] is False and after_preview["state"]["sel"] is None and after_preview["state"]["nodes"] == 40, after_preview["state"])

            page.keyboard.press("Escape")
            page.wait_for_timeout(140)
            esc_state = page.evaluate(
                """() => ({panelHidden: document.querySelector('#copilotPanel').hidden,
                    chatHidden: document.querySelector('#cpChatView').hidden, contextHidden: document.querySelector('#cpContextView').hidden,
                    active: document.activeElement ? document.activeElement.id : ''})"""
            )
            check("Escape exits the context view to chat without closing the panel and restores focus", (not esc_state["panelHidden"]) and (not esc_state["chatHidden"]) and esc_state["contextHidden"] and esc_state["active"] == "cpCtxPreviewBtn", esc_state)
            open_ctx(page, "main")
            st = ctx_state(page)
            check("tapping the source bar summary also opens the context preview", (not st["contextHidden"]) and st["summary"] == bar0["summary"], st["summary"])
            page.locator("#cpContextBack").click()
            page.wait_for_timeout(140)
            back_state = page.evaluate("() => ({chatHidden: document.querySelector('#cpChatView').hidden, contextHidden: document.querySelector('#cpContextView').hidden, active: document.activeElement ? document.activeElement.id : ''})")
            check("back button returns to chat and restores composer focus on desktop", (not back_state["chatHidden"]) and back_state["contextHidden"] and back_state["active"] == "cpInput", back_state)

            # ==================================================================
            # 2. Single selection on default doc (s1): structure + notes + citations
            # ==================================================================
            print("\n== single selection: s1 focus with title-only structure ==")
            data_before_single = data(page)
            page.evaluate("() => MindCanvas.select('s1')")
            page.wait_for_timeout(350)
            summary_single = page.locator("#cpCtxSummary").inner_text()
            check("selection changes live-update the source bar while the panel is open", summary_single.startswith("单节点「§1 概览：从监控到可观测性」 · 7 节点 · ") and summary_single.endswith("字符"), summary_single)

            open_ctx(page, "main")
            st = ctx_state(page)
            check("single-node mode is described in the live summary", "当前：单节点（读取选中节点与必要的父子结构）" in st["autoDesc"] and "选中节点「§1 概览：从监控到可观测性」" in st["live"] and "必要的祖先路径、直接子节点和关联端点（仅标题结构，不发送其正文）" in st["live"] and re.match(r"^节点 7/40 · 关联 0/5 · \d+/28000 字符$", st["counts"]) is not None and st["title"] == "上下文预览 · 单节点", st)
            roles = {it["id"]: it for it in st["items"]}
            check("single-node preview marks the focused node full and ancestors/children title-only", list(roles) == ["root", "s1", "s1-p1", "s1-p2", "s1-p3", "s1-p4", "s1-pillars"] and roles["root"]["role"] == "祖先 · 仅标题" and roles["root"]["note"] == "仅标题结构（不发送正文）" and roles["s1"]["role"] == "选中" and roles["s1"]["note"].startswith("正文完整发送 · ") and all(roles[k]["role"] == "子节点 · 仅标题" and roles[k]["note"] == "仅标题结构（不发送正文）" for k in ("s1-p1", "s1-p2", "s1-p3", "s1-p4", "s1-pillars")), roles)
            s1_note_len = int(re.search(r"正文完整发送 · (\d+) 字符", roles["s1"]["note"]).group(1))
            check("single-node preview reports the focused node's real note length", s1_note_len == len(baseline["data"]["root"]["children"][0]["note"]), s1_note_len)

            raw1 = st["raw"]
            order1, blocks1 = raw_blocks(raw1)
            check("single-node raw context contains selected node + ancestors + direct children only", order1 == ["root", "s1", "s1-p1", "s1-p2", "s1-p3", "s1-p4", "s1-pillars"] and raw1.startswith("[知识上下文]\n模式：单节点\n") and raw_header(raw1, "范围：").startswith("范围：选中节点「§1 概览：从监控到可观测性」（完整标题与正文）+ 祖先路径、直接子节点与关联端点（仅标题结构）") and "节点：7 个（文档共 40 个）" in raw1 and "正文：完整提供 1 个节点的正文" in raw1, raw1[:800])
            c688 = {
                "s1_note": "\n  note: " in blocks1["s1"],
                "s1_phrase": "从被动监控走向主动探索" in blocks1["s1"],
                "s1_tags": "tags=概览、监控" in blocks1["s1"],
                "root_ancestor": "role=ancestor" in blocks1["root"],
                "root_no_note": "\n  note:" not in blocks1["root"],
                "no_doc_anchor": "文档定位" not in raw1,
                "children_title_only": all("role=child" in blocks1[k] and "\n  note:" not in blocks1[k] for k in ("s1-p1", "s1-p2", "s1-p3", "s1-p4", "s1-pillars")),
                "no_s1p3_note": "高基数标签、全量日志与长留存策略" not in raw1,
                "no_rel_sampling": "rel-sampling" not in raw1,
            }
            check("focused node sends full note and tags; ancestors and children send title only", all(c688.values()), c688)
            check("single-node context excludes unrelated branches", "id=s2 |" not in raw1 and "id=s3-e1 |" not in raw1 and "id=s9 |" not in raw1 and raw1.count("- id=") == 7, raw_ids(raw1))

            page.screenshot(path=str(ART / "copilot-context-single.png"))
            after_single = page.evaluate("() => ({data: MindCanvas.getData(), state: MindCanvas.getState()})")
            check("selecting and previewing a single node does not alter document content or dirty state", after_single["data"] == data_before_single and after_single["state"]["dirty"] is False and after_single["state"]["sel"] == "s1", after_single["state"])

            back_to_chat(page)
            configure(page, base_url, SECRET, "mock-model")
            check("API configured against local mock for context payload tests", "mock-model" in page.locator("#cpModelLabel").inner_text() and page.locator("#cpModelLabel").evaluate("el => el.classList.contains('online')"), page.locator("#cpModelLabel").inner_text())

            structured_reply = (
                "好的，下面是回答：\n\n"
                "【知识库依据】\n"
                "- §1 概览说明了可观测性三大支柱 [[s1]]。\n"
                "- 这一条引用不存在的节点 [[ghost-node]]，也不在当前单节点上下文中 [[s2]]。\n"
                "【模型补充】\n"
                "通用知识补充（非知识库事实）[[fake-2]]。\n"
                "【推测与建议】\n"
                "建议结合具体场景继续验证 [[s1]]。"
            )
            before_reqs = req_count()
            before_msgs = len(chat_state(page))
            queue_reply(structured_reply)
            send_message(page, "单节点问题")
            reply = wait_reply(page, before_msgs)
            check("single-node request was sent to the mock SSE endpoint", req_count() == before_reqs + 1, req_count() - before_reqs)
            req = last_body()
            msgs = req.get("messages") or []
            sys_msg = msgs[0].get("content", "") if msgs and isinstance(msgs[0], dict) and msgs[0].get("role") == "system" else ""
            post = post_requests()[-1]
            check("first request sends fresh system prompt with single-node context plus the user turn", len(msgs) == 2 and msgs[0].get("role") == "system" and msgs[1] == {"role": "user", "content": "单节点问题"} and post.get("authorization") == "Bearer " + SECRET and req.get("model") == "mock-model" and req.get("stream") is True, (len(msgs), msgs[1:], post.get("authorization", "")[:12]))
            check("system prompt asks for the three sections, real [[nodeId]] citations and read-only behavior", all(k in sys_msg for k in ("【知识库依据】", "【模型补充】", "【推测与建议】", "[[nodeId]]", "只读", "不要编造", "禁止编造 nodeId", "不要声称或尝试新增、修改、删除、移动知识库节点")), sys_msg[:300])
            check("system prompt embeds the exact single-node context once", sys_msg.count("[知识上下文]") == 1 and sys_msg.count("【本轮知识上下文】") == 1 and "[引用限制]" in sys_msg and "模式：单节点" in sys_msg and "id=s1 | parent=root | role=focus | title=§1 概览：从监控到可观测性 | tags=概览、监控" in sys_msg and "id=root | parent=null | role=ancestor" in sys_msg and "文档定位" not in sys_msg and "id=s2 |" not in sys_msg, sys_msg[:700])
            check("request body carries no API key and user message carries no context block", SECRET not in json.dumps(req, ensure_ascii=False) and "[知识上下文]" not in msgs[1].get("content", ""), json.dumps(msgs[-1], ensure_ascii=False)[:200])

            ms = chat_state(page)
            user_row, asst_row = ms[-2], ms[-1]
            check("user turn records the attached context mode, counts and size", user_row["role"] == "user" and re.match(r"^已附加上下文：单节点 · 7 节点 · 0 关联 · \d+ 字符$", user_row["meta"]) is not None, user_row["meta"])
            check("structured answer renders preamble plus three labeled sections", asst_row["rich"] and "好的，下面是回答：" in asst_row["preamble"] and [s["cls"] for s in asst_row["sections"]] == ["cp-ans-sec cp-sec-evidence", "cp-ans-sec cp-sec-supplement", "cp-ans-sec cp-sec-speculation"] and [s["head"] for s in asst_row["sections"]] == ["知识库依据", "模型补充", "推测与建议"] and "§1 概览说明了可观测性三大支柱" in asst_row["sections"][0]["body"] and "通用知识补充（非知识库事实）" in asst_row["sections"][1]["body"] and "建议结合具体场景继续验证" in asst_row["sections"][2]["body"] and (not asst_row["error"]), asst_row["sections"])
            cites = asst_row["cites"]
            invalids = asst_row["invalids"]
            check("valid citations become clickable node-id buttons", len(cites) == 2 and all(c["id"] == "s1" and c["tag"] == "BUTTON" and "§1 概览" in c["text"] and c["aria"].startswith("定位到节点 §1 概览") and "（s1）" in c["title"] for c in cites), cites)
            check("fabricated and out-of-context citations are non-clickable invalid markers", len(invalids) == 3 and [s["id"] for s in invalids] == ["ghost-node", "s2", "fake-2"] and all(s["tag"] == "SPAN" and "无法核验引用：" in s["text"] and "不在本轮知识上下文" in s["title"] for s in invalids) and 'data-node-id="s2"' not in asst_row["bubbleHtml"] and 'data-node-id="ghost-node"' not in asst_row["bubbleHtml"] and 'data-node-id="fake-2"' not in asst_row["bubbleHtml"], invalids)
            check("invalid citation count is summarized in the message meta", asst_row["meta"] == "已忽略 3 个无法核验的节点引用" and asst_row["metaHidden"] is False and "无法核验引用：s2" in asst_row["bubble"] and "无法核验引用：ghost-node" in asst_row["bubble"], asst_row["meta"])
            page.screenshot(path=str(ART / "copilot-context-structured.png"))

            # Clicking a valid citation locates the node (already selected s1 here) and shows a toast.
            page.locator("#cpMessages .cp-msg:last-child .cp-cite").first.click()
            page.wait_for_timeout(300)
            toast_state = page.evaluate("() => ({cls: document.querySelector('#toast').className, text: document.querySelector('#toast').innerText})")
            check("clicking a valid citation triggers node location feedback", "show" in toast_state["cls"] and toast_state["text"].startswith("已定位到节点：§1 概览"), toast_state)
            check("citation click leaves the message turn and panel intact on desktop", len(chat_state(page)) == len(ms) and page.locator("#copilotPanel").is_visible(), len(chat_state(page)))

            # Stale citations: after loading a doc without s1, old s1 citations must become unverifiable.
            load_doc(page, RICH)
            ms_rich = chat_state(page)
            old_asst = ms_rich[-1]
            invalids_after = old_asst["invalids"]
            check("document change live-updates the context bar to the new full-KB size", page.locator("#cpCtxSummary").inner_text().startswith("全知识库 · 8 节点 · 3 条关联 · "), page.locator("#cpCtxSummary").inner_text())
            check("old citations invalidate when their nodes disappear from the document", len(old_asst["cites"]) == 0 and len(invalids_after) == 5 and old_asst["meta"] == "已忽略 5 个无法核验的节点引用" and "§1 概览说明了可观测性三大支柱" in old_asst["bubbleHtml"], (len(old_asst["cites"]), len(invalids_after), old_asst["meta"]))
            sel_before_invalid_click = state(page)["sel"]
            page.locator("#cpMessages .cp-msg.assistant .cp-cite-invalid").last.click()
            page.wait_for_timeout(200)
            check("stale citation markers are inert and never select or jump to a node", state(page)["sel"] == sel_before_invalid_click and page.locator("#copilotPanel").is_visible(), state(page)["sel"])

            rich_data_before = data(page)
            check("rich fixture preserves custom fields and filters dangling relations on load", rich_data_before["root"]["children"][0].get("customField") == {"keep": True} and len(rich_data_before["relations"]) == 3 and all(r["id"] != "rel-ghost" for r in rich_data_before["relations"]), rich_data_before.get("relations"))

            # ==================================================================
            # 3. Rich fixture: full -> single -> multi -> branch -> fallbacks
            # ==================================================================
            print("\n== rich fixture: full / single / multi / branch modes ==")
            open_ctx(page, "main")
            st = ctx_state(page)
            exp_rich = ["root", "a", "a1", "a1i", "a2", "b", "b1", "c"]
            check("rich full-KB preview lists all 8 nodes, 3 relations and omits the filtered dangling relation", st["autoChecked"] and re.match(r"^节点 8/8 · 关联 3/3 · \d+/28000 字符$", st["counts"]) is not None and [it["id"] for it in st["items"]] == exp_rich and all(it["role"] == "全量" and it["note"].startswith("正文完整发送 · ") for it in st["items"]) and "关联线（3）" in st["rels"] and "章节 A：指标与告警 → 小节 B1：采集管道" in st["rels"] and "「指标联动日志」" in st["rels"] and "a → b1" in st["rels"] and "悬空" not in st["rels"], st["rels"])
            raw_full = st["raw"]
            check("rich full-KB raw context contains hierarchy, notes, tags and all real relations", raw_blocks(raw_full)[0] == exp_rich and all(tok in raw_full for tok in ("A1-NOTE", "A1I-NOTE", "A2-NOTE", "BETA", "B1-NOTE", "GAMMA", "ALPHA", "tags=指标、SLI", "tags=信号", "- rel=rel-ab | from=a -> to=b1 | label=指标联动日志", "- rel=rel-a1-c | from=a1 -> to=c | label=告警触发排障", "- rel=rel-b-b1 | from=b -> to=b1 | label=包含", "关联线：3 条（文档共 3 条）", "正文：完整提供 8 个节点的正文")) and "missing-node" not in raw_full and "悬空" not in raw_full, raw_full)

            # Select a1 while the preview stays open: view and bar must update live.
            page.evaluate("() => MindCanvas.select('a1')")
            page.wait_for_timeout(320)
            st = ctx_state(page)
            check("selecting a node while preview is open live-updates bar, live text and counts", st["summary"].startswith("单节点「小节 A1：黄金信号」 · 5 节点 · 1 条关联 · ") and st["autoDesc"] == "当前：单节点（读取选中节点与必要的父子结构）" and "选中节点「小节 A1：黄金信号」" in st["live"] and re.match(r"^节点 5/8 · 关联 1/3 · \d+/28000 字符$", st["counts"]) is not None and st["title"] == "上下文预览 · 单节点", (st["summary"], st["counts"]))

            items_a1 = st["items"]
            raw_a1 = st["raw"]
            order_a1, blocks_a1 = raw_blocks(raw_a1)
            check("rich single-node preview shows ancestor/focus/child/relation roles with note states", [(it["id"], it["role"]) for it in items_a1] == [("root", "祖先 · 仅标题"), ("a", "祖先 · 仅标题"), ("a1", "选中"), ("a1i", "子节点 · 仅标题"), ("c", "关联端点 · 仅标题")] and items_a1[2]["note"].startswith("正文完整发送 · ") and all(it["note"] == "仅标题结构（不发送正文）" for it in (items_a1[0], items_a1[1], items_a1[3], items_a1[4])) and "关联线（1）" in st["rels"] and "「告警触发排障」" in st["rels"] and "rel-ab" not in st["rels"], (items_a1, st["rels"]))
            check("rich single-node raw sends focus note/tags and title-only structure for relations", order_a1 == ["root", "a", "a1", "a1i", "c"] and "A1-NOTE" in blocks_a1["a1"] and "tags=信号" in blocks_a1["a1"] and "role=focus" in blocks_a1["a1"] and all("role=" in blocks_a1[k] and "\n  note:" not in blocks_a1[k] for k in ("root", "a", "a1i", "c")) and all(tok not in raw_a1 for tok in ("根节点正文", "ALPHA", "A1I-NOTE", "GAMMA", "A2-NOTE", "BETA")) and raw_relation_lines(raw_a1) == ["- rel=rel-a1-c | from=a1 -> to=c | label=告警触发排障"] and "id=a2 |" not in raw_a1 and "id=b |" not in raw_a1, raw_a1)

            # Multi-selection via real Ctrl+click on canvas (panel closed so it cannot overlap).
            back_to_chat(page)
            page.locator("#cpCloseBtn").click()
            page.wait_for_timeout(150)
            page.evaluate("() => { MindCanvas.select('a1'); }")
            page.wait_for_timeout(200)
            page.evaluate("() => MindCanvas.fit()")
            page.wait_for_timeout(500)
            box_b = page.locator('.node[data-id="b"] .box').first.bounding_box()
            assert box_b, "node b not visible for Ctrl+click"
            page.keyboard.down("Control")
            page.mouse.click(box_b["x"] + box_b["width"] / 2, box_b["y"] + box_b["height"] / 2)
            page.keyboard.up("Control")
            page.wait_for_timeout(360)
            multi_state = state(page)
            check("real Ctrl+click selects a1 + b on the canvas", set(multi_state["multiSel"]) == {"a1", "b"} and multi_state["sel"] == "b", multi_state)
            page.locator("#copilotOrb").click()
            page.wait_for_timeout(220)
            check("multi-selection source bar summarizes both selected nodes", page.locator("#cpCtxSummary").inner_text().startswith("多节点 · 2 个选中节点 · ") and "2 条关联" in page.locator("#cpCtxSummary").inner_text(), page.locator("#cpCtxSummary").inner_text())
            open_ctx(page, "preview")
            st = ctx_state(page)
            raw_multi = st["raw"]
            order_multi, blocks_multi = raw_blocks(raw_multi)
            check("multi-node mode describes both selected nodes and their relations", st["autoChecked"] and "当前：多节点（读取全部选中节点及其关系）" in st["autoDesc"] and "2 个选中节点的标题与正文" in st["live"] and re.match(r"^节点 7/8 · 关联 2/3 · \d+/28000 字符$", st["counts"]) is not None and [(it["id"], it["role"]) for it in st["items"]] == [("root", "祖先 · 仅标题"), ("a", "祖先 · 仅标题"), ("a1", "选中"), ("a1i", "子节点 · 仅标题"), ("b", "选中"), ("b1", "子节点 · 仅标题"), ("c", "关联端点 · 仅标题")], (st["items"], st["counts"], st["live"]))
            check("multi-node raw sends full notes for both focus nodes and includes relations touching either", order_multi == ["root", "a", "a1", "a1i", "b", "b1", "c"] and "A1-NOTE" in blocks_multi["a1"] and "BETA" in blocks_multi["b"] and all("\n  note:" not in blocks_multi[k] for k in ("root", "a", "a1i", "b1", "c")) and all(tok not in raw_multi for tok in ("根节点正文", "ALPHA", "A1I-NOTE", "B1-NOTE", "GAMMA", "A2-NOTE")) and raw_relation_lines(raw_multi) == ["- rel=rel-a1-c | from=a1 -> to=c | label=告警触发排障", "- rel=rel-b-b1 | from=b -> to=b1 | label=包含"] and "rel-ab" not in raw_multi, raw_multi)
            check("multi-node preview lists only the two applicable relations", "关联线（2）" in st["rels"] and "「告警触发排障」" in st["rels"] and "「包含」" in st["rels"] and "「指标联动日志」" not in st["rels"], st["rels"])

            # Branch mode: explicit selection, options, default, serialization.
            page.locator("#cpCtxModeBranch").check()
            page.wait_for_timeout(220)
            st = ctx_state(page)
            check("branch mode reveals an indented branch selector with every non-root node", st["branchChecked"] and (not st["branchHidden"]) and [o["value"] for o in st["branchOptions"]] == ["a", "a1", "a1i", "a2", "b", "b1", "c"] and st["branchOptions"][0]["label"] == "章节 A：指标与告警（a）" and st["branchOptions"][1]["label"].startswith("\u3000小节 A1：黄金信号") and st["branchOptions"][2]["label"].startswith("\u3000\u3000要点 A1.1：延迟指标") and all("root" not in o["value"] for o in st["branchOptions"]), st["branchOptions"])
            check("entering branch mode defaults to the current selection's branch", st["branchValue"] == "b" and st["summary"].startswith("章节 / 分支「章节 B：日志与采集」 · "), (st["branchValue"], st["summary"]))

            page.locator("#cpBranchSelect").select_option("a")
            page.wait_for_timeout(220)
            st = ctx_state(page)
            raw_branch = st["raw"]
            order_branch, blocks_branch = raw_blocks(raw_branch)
            check("explicit branch selection serializes the branch subtree plus ancestors/relation endpoints", st["summary"].startswith("章节 / 分支「章节 A：指标与告警」 · 7 节点 · 2 条关联 · ") and st["title"] == "上下文预览 · 章节 / 分支「章节 A：指标与告警」" and "分支「章节 A：指标与告警」完整子树" in st["live"] and re.match(r"^节点 7/8 · 关联 2/3 · \d+/28000 字符$", st["counts"]) is not None, (st["summary"], st["counts"]))
            check("branch preview marks branch root/descendants full and ancestors/external endpoints title-only", [(it["id"], it["role"]) for it in st["items"]] == [("root", "祖先 · 仅标题"), ("a", "分支"), ("a1", "分支后代"), ("a1i", "分支后代"), ("a2", "分支后代"), ("b1", "关联端点 · 仅标题"), ("c", "关联端点 · 仅标题")] and all(it["note"].startswith("正文完整发送 · ") for it in st["items"][1:5]) and all(it["note"] == "仅标题结构（不发送正文）" for it in (st["items"][0], st["items"][5], st["items"][6])), st["items"])
            check("branch raw context includes branch header, subtree notes/tags and related relations", raw_branch.startswith("[知识上下文]\n模式：章节 / 分支\n") and "分支：章节 A：指标与告警（id=a）" in raw_branch and "范围：分支「章节 A：指标与告警」的完整子树（4 个节点，含正文）+ 祖先路径与关联端点（仅标题结构）" in raw_branch and order_branch == ["root", "a", "a1", "a1i", "a2", "b1", "c"] and "role=branch" in blocks_branch["a"] and "tags=指标、SLI" in blocks_branch["a"] and "ALPHA" in blocks_branch["a"] and all("role=descendant" in blocks_branch[k] and "\n  note:" in blocks_branch[k] for k in ("a1", "a1i", "a2")) and all(tok in raw_branch for tok in ("A1-NOTE", "A1I-NOTE", "A2-NOTE", "tags=信号")) and "\n  note:" not in blocks_branch["root"] and "\n  note:" not in blocks_branch["b1"] and "\n  note:" not in blocks_branch["c"] and all(tok not in raw_branch for tok in ("根节点正文", "BETA", "B1-NOTE", "GAMMA", "id=b |")) and raw_relation_lines(raw_branch) == ["- rel=rel-ab | from=a -> to=b1 | label=指标联动日志", "- rel=rel-a1-c | from=a1 -> to=c | label=告警触发排障"] and "rel-b-b1" not in raw_branch, raw_branch)
            page.screenshot(path=str(ART / "copilot-context-branch.png"))

            # Switching back to auto clears the explicit branch; re-entering picks the live selection again.
            page.locator("#cpCtxModeAuto").check()
            page.wait_for_timeout(220)
            st = ctx_state(page)
            check("switching back to auto follows multi-selection and hides the branch selector", st["autoChecked"] and st["branchHidden"] and "当前：多节点" in st["autoDesc"] and st["summary"].startswith("多节点 · 2 个选中节点 · ") and "2 个选中节点的标题与正文" in st["live"], (st["autoDesc"], st["summary"], st["live"]))
            page.locator("#cpCtxModeBranch").check()
            page.wait_for_timeout(220)
            st = ctx_state(page)
            check("explicit branch choice is not remembered after returning to auto", st["branchValue"] == "b" and st["autoChecked"] is False, st["branchValue"])

            # Stale branch fallback: branch 'a' disappears from the newly loaded document.
            page.locator("#cpBranchSelect").select_option("a")
            page.wait_for_timeout(220)
            load_doc(page, RICH_B)
            st = ctx_state(page)
            raw_fb = st["raw"]
            check("missing branch falls back to auto mode without errors and explains the fallback", st["autoChecked"] and (not st["branchChecked"]) and st["branchHidden"] and "已回退到自动模式" in st["autoDesc"] and "整个知识库" in st["live"] and re.match(r"^节点 4/4 · 关联 1/1 · \d+/28000 字符$", st["counts"]) is not None and st["summary"].startswith("全知识库 · 4 节点 · 1 条关联 · "), (st["autoDesc"], st["summary"], st["counts"]))
            check("fallback context reads the new document tree and relations", raw_fb.startswith("[知识上下文]\n模式：全知识库\n") and "文档标题：回退测试库" in raw_fb and raw_blocks(raw_fb)[0] == ["root", "x", "x1", "y"] and all(tok in raw_fb for tok in ("X-NOTE", "X1-NOTE", "Y-NOTE", "- rel=rel-xy | from=x -> to=y | label=对照")) and "id=a |" not in raw_fb, raw_fb)

            # Branch mode with no branch options (single root) falls back cleanly.
            # Use a real click (not check()) because the radio immediately reverts to auto.
            load_doc(page, SINGLE_ROOT)
            page.locator("#cpCtxModeBranch").click()
            page.wait_for_timeout(220)
            st = ctx_state(page)
            check("branch mode with a root-only document falls back to auto/full context", st["autoChecked"] and (not st["branchChecked"]) and st["branchHidden"] and "已回退到自动模式" in st["autoDesc"] and "整个知识库的全部 1 个节点" in st["live"] and re.match(r"^节点 1/1 · 关联 0/0 · \d+/28000 字符$", st["counts"]) is not None and raw_blocks(st["raw"])[0] == ["root"] and "唯一根节点正文" in st["raw"], (st["autoDesc"], st["counts"]))

            # Relations-only knowledge content still counts as non-empty.
            load_doc(page, REL_ONLY)
            st = ctx_state(page)
            check("relations-only document is treated as meaningful knowledge content", st["autoChecked"] and "空知识库" not in st["summary"] and st["summary"].startswith("全知识库 · 3 节点 · 1 条关联 · ") and "整个知识库的全部 3 个节点" in st["live"] and "1 条关联线" in st["live"] and st["items"] and all(it["title"] == "（无标题）" for it in st["items"]) and "关联线（1）" in st["rels"] and "空标题关联" in st["rels"] and "（无标题） → （无标题）" in st["rels"], (st["summary"], st["live"], st["rels"]))
            raw_rel = st["raw"]
            check("relations-only raw context keeps empty-title nodes and the relation", raw_blocks(raw_rel)[0] == ["root", "p", "q"] and raw_rel.count("title=（无标题）") == 3 and raw_relation_lines(raw_rel) == ["- rel=rel-pq | from=p -> to=q | label=空标题关联"] and "（无标题）" in st["rels"], raw_rel)

            # ==================================================================
            # 4. Context ignores layout, coordinates and fold state
            # ==================================================================
            print("\n== context independence from layout, geometry and fold state ==")
            load_doc(page, RICH)
            st = ctx_state(page)
            raw_a = st["raw"]
            exp_rich = ["root", "a", "a1", "a1i", "a2", "b", "b1", "c"]
            check("reference branch context is ready for invariance checks", st["autoChecked"] and raw_blocks(raw_a)[0] == exp_rich, st["autoDesc"])

            page.evaluate("() => MindCanvas.setLayout('timeline')")
            page.wait_for_timeout(650)
            st = ctx_state(page)
            raw_t = st["raw"]
            check("switching layout to timeline does not change the serialized knowledge context", data(page)["layout"] == "timeline" and raw_t == raw_a and "timeline" not in raw_t and "fishbone" not in raw_t and "mindmap" not in raw_t, (data(page)["layout"], len(raw_t), len(raw_a)))

            page.evaluate("() => MindCanvas.setLayout('fishbone')")
            page.wait_for_timeout(650)
            st = ctx_state(page)
            raw_f = st["raw"]
            check("switching layout to fishbone leaves the knowledge context identical", data(page)["layout"] == "fishbone" and raw_f == raw_a and "fishbone" not in raw_f, (data(page)["layout"], len(raw_f), len(raw_a)))

            # Collapse all / expand all change persisted view flags but not knowledge context.
            back_to_chat(page)
            page.locator("#cpCloseBtn").click()
            page.wait_for_timeout(150)
            page.locator('#toolbar [data-act="collapse"]').click()
            page.wait_for_timeout(500)
            collapsed_flags = page.evaluate("() => { const out=[]; (function w(n){ if (n.collapsed) out.push(n.id); (n.children||[]).forEach(w); })(MindCanvas.getData().root); return out; }")
            page.locator("#copilotOrb").click()
            page.wait_for_timeout(200)
            open_ctx(page, "preview")
            st = ctx_state(page)
            raw_collapsed = st["raw"]
            check("collapsing branches marks view flags but does not remove notes/relations from context", len(collapsed_flags) >= 2 and raw_collapsed == raw_a, (collapsed_flags, len(raw_collapsed), len(raw_a)))

            back_to_chat(page)
            page.locator("#cpCloseBtn").click()
            page.wait_for_timeout(150)
            page.locator('#toolbar [data-act="expand"]').click()
            page.wait_for_timeout(450)
            page.locator("#copilotOrb").click()
            page.wait_for_timeout(200)
            open_ctx(page, "preview")
            st = ctx_state(page)
            check("expanding all branches also leaves the knowledge context identical", st["raw"] == raw_a, (len(st["raw"]), len(raw_a)))
            after_layouts = data(page)
            check("layout/fold operations preserve custom node fields while context stays read-only", after_layouts["root"]["children"][0].get("customField") == {"keep": True} and after_layouts["layout"] == "fishbone", after_layouts["layout"])

            # ==================================================================
            # 5. Context budget: fair truncation, omitted notes, dropped nodes
            # ==================================================================
            print("\n== context budget: truncation, omitted notes, dropped nodes ==")
            load_doc(page, long_notes_fixture())
            st = ctx_state(page)
            raw_long = st["raw"]
            m_counts = re.search(r"^节点 9/9 · 关联 0/0 · (\d+)/28000 字符$", st["counts"])
            check("long-note context fills but never exceeds the 28000-char budget", m_counts is not None and int(m_counts.group(1)) == len(raw_long) and 27000 <= len(raw_long) <= BUDGET and "部分已截断" in st["summary"] and "9 节点" in st["summary"], (st["counts"], len(raw_long), st["summary"]))
            check("short note stays complete while every long note is truncated with explicit markers", "SHORT-NOTE-完整保留" in raw_long and raw_long.count("…[正文已截断]") == 7 and raw_long.count("（正文省略）") == 0 and "正文：完整 1 个 / 已截断 7 个 / 已省略 0 个（上下文预算 28000 字符）" in raw_long and all(f"id=n{i} |" in raw_long and f"N{i}-" in raw_long for i in range(1, 8)), raw_header(raw_long, "正文："))
            long_items = {it["id"]: it for it in st["items"]}
            sent_lens = []
            for i in range(1, 8):
                mm = re.match(r"^正文已截断 · 发送 (\d+) / (\d+) 字符$", long_items[f"n{i}"]["note"])
                sent_lens.append(int(mm.group(1)) if mm else -1)
            check("note budget is water-filled fairly across long notes", len(sent_lens) == 7 and min(sent_lens) > 1000 and max(sent_lens) - min(sent_lens) <= 5 and long_items["short"]["note"] == "正文完整发送 · 15 字符", (sent_lens, long_items["short"]["note"]))
            check("preview warning states exactly how many notes were truncated", (not st["warnHidden"]) and st["warn"].strip() == "7 个节点的正文已截断。", st["warn"])

            load_doc(page, many_notes_fixture(), wait=650)
            st = ctx_state(page)
            raw_many = st["raw"]
            m_counts = re.search(r"^节点 231/231 · 关联 0/0 · (\d+)/28000 字符$", st["counts"])
            m_warn = re.search(r"(\d+) 个节点的正文已截断。 (\d+) 个节点的正文已省略。", st["warn"])
            partial_n, omitted_n = (int(m_warn.group(1)), int(m_warn.group(2))) if m_warn else (-1, -1)
            check("many-note context omits some notes and partially truncates the rest within budget", m_counts is not None and int(m_counts.group(1)) == len(raw_many) and len(raw_many) <= BUDGET and m_warn is not None and partial_n > 0 and omitted_n > 0 and partial_n + omitted_n == 230 and raw_many.count("（正文省略）") == omitted_n and raw_many.count("…[正文已截断]") == partial_n and raw_many.count("- id=") == 231, (st["counts"], st["warn"], len(raw_many)))
            check("preview explains truncated/omitted notes in warning and counts header", (not st["warnHidden"]) and f"{partial_n} 个节点的正文已截断" in st["warn"] and f"{omitted_n} 个节点的正文已省略" in st["warn"] and f"已截断 {partial_n} 个 / 已省略 {omitted_n} 个" in raw_header(raw_many, "正文："), st["warn"])
            check("preview caps the rendered node list at 200 rows and points to the raw context", len(st["items"]) == 200 and st["more"] == "另有 31 个节点未在此列表展开，完整内容见下方上下文原文。", (len(st["items"]), st["more"]))
            page.evaluate("() => { const b = document.querySelector('#cpContextView .cp-ctx-body'); if (b) b.scrollTop = 0; }")
            page.screenshot(path=str(ART / "copilot-context-budget.png"))

            load_doc(page, huge_tree_fixture(), wait=750)
            st = ctx_state(page)
            raw_huge = st["raw"]
            m_counts = re.search(r"^节点 (\d+)/221 · 关联 0/0 · (\d+)/28000 字符$", st["counts"])
            node_n = int(m_counts.group(1)) if m_counts else -1
            m_warn = re.search(r"超出上下文预算：(\d+) 个节点未发送。", st["warn"])
            dropped_n = int(m_warn.group(1)) if m_warn else -1
            check("structural overflow drops low-priority nodes with an explicit omission summary", m_counts is not None and int(m_counts.group(2)) == len(raw_huge) and len(raw_huge) <= BUDGET and 40 <= node_n < 200 and dropped_n == 221 - node_n and f"预算省略：节点 {dropped_n} 个、关联线 0 条" in raw_huge and "部分已截断" in st["summary"], (st["counts"], st["warn"], len(raw_huge)))
            check("dropped nodes are absent from raw/valid list while retained context stays complete", raw_ids(raw_huge) == raw_ids(raw_huge)[:node_n] and len(raw_ids(raw_huge)) == node_n == len(st["items"]) and "id=h1 |" in raw_huge and "id=h220 |" not in raw_huge and "id=h219 |" not in raw_huge and raw_huge.rstrip().endswith("只能引用 [节点] 中列出的 id；不要编造节点或引用未列出的 nodeId。"), (len(raw_ids(raw_huge)), node_n, raw_huge[-200:]))

            # ==================================================================
            # 6. Empty knowledge base
            # ==================================================================
            print("\n== empty knowledge base ==")
            load_doc(page, EMPTY)
            st = ctx_state(page)
            check("empty KB bar, live text, counts, warning and raw placeholder explain nothing will be sent", st["summary"] == "知识库为空 · 不附带知识上下文" and st["title"] == "上下文预览 · 知识库为空" and st["live"] == "当前知识库没有可发送的标题、正文、标签或关联内容，本轮不会附带知识上下文，模型也不能引用任何节点。" and st["counts"] == "0 字符" and (not st["warnHidden"]) and st["warn"] == "知识库为空：本轮不会附带任何知识节点，也不能引用节点。" and st["emptyItems"] == 1 and st["items"] == [] and st["raw"] == "（当前知识库为空，本轮不附带知识上下文）" and st["rawMeta"] == "本轮不附带知识上下文" and st["relsHidden"], st)
            back_to_chat(page)
            before_msgs = len(chat_state(page))
            queue_reply("【知识库依据】\n知识库为空，没有依据 [[root]]。\n【模型补充】\n无\n【推测与建议】\n无")
            send_message(page, "空库问题")
            reply = wait_reply(page, before_msgs)
            body = last_body()
            msgs = body.get("messages") or []
            sys_msg = msgs[0].get("content", "") if msgs else ""
            check("empty-KB request sends no knowledge nodes and forbids all citations", "当前知识库为空" in sys_msg and "请勿输出任何 [[nodeId]] 引用" in sys_msg and "【本轮知识上下文】" in sys_msg and "[知识上下文]" not in sys_msg and "[节点]" not in sys_msg and "[引用限制]" not in sys_msg and "id=root" not in sys_msg, sys_msg)
            chat_after_empty = chat_state(page)
            user_empty, asst_empty = chat_after_empty[-2], chat_after_empty[-1]
            check("empty-KB user meta and assistant citations reflect the missing context", user_empty["meta"] == "未附加上下文：当前知识库为空" and len(asst_empty["cites"]) == 0 and len(asst_empty["invalids"]) == 1 and asst_empty["invalids"][0]["id"] == "root" and asst_empty["meta"] == "已忽略 1 个无法核验的节点引用" and [s["head"] for s in asst_empty["sections"]] == ["知识库依据", "模型补充", "推测与建议"], (user_empty["meta"], asst_empty["invalids"], asst_empty["meta"]))
            check("empty-KB exchange leaves the empty document untouched", data(page)["root"]["text"] == "" and (data(page)["root"].get("children") or []) == [] and data(page)["relations"] == [], data(page)["root"])

            # ==================================================================
            # 7. Answer format variants, odd citations and untrusted-text safety
            # ==================================================================
            print("\n== format variants, citation edge cases and DOM safety ==")
            load_doc(page, RICH)
            back_to_chat(page)
            before_msgs = len(chat_state(page))
            queue_reply("知识库依据：说明 [[a1]]。\n### 模型补充\n补充内容 [[bogus]]。\n**【推测与建议】**\n推测内容。")
            send_message(page, "格式变体问题")
            reply = wait_reply(page, before_msgs)
            check("markdown/colon variants of the three section labels are recognized", [s["head"] for s in reply["sections"]] == ["知识库依据", "模型补充", "推测与建议"] and reply["preamble"] == "" and "说明" in reply["sections"][0]["body"] and "补充内容" in reply["sections"][1]["body"] and "推测内容" in reply["sections"][2]["body"] and [c["id"] for c in reply["cites"]] == ["a1"] and [s["id"] for s in reply["invalids"]] == ["bogus"] and reply["meta"] == "已忽略 1 个无法核验的节点引用", reply)

            load_doc(page, SAFE_X)
            back_to_chat(page)
            open_ctx(page, "preview")
            st = ctx_state(page)
            preview_safe = page.evaluate(
                """() => ({
                    itemTitle: document.querySelector('#cpPreviewList .cp-pv-title')?.textContent || '',
                    img: document.querySelectorAll('#cpPreviewList img, #cpPreviewList script, #cpPreviewList b').length,
                    raw: document.querySelector('#cpPreviewRaw').textContent,
                    xss: window.__xss ?? null
                })"""
            )
            check("untrusted node titles/notes render as text in the preview (no HTML injection)", preview_safe["itemTitle"] == "安全节点 <b>加粗</b>" and preview_safe["img"] == 0 and "<script>window.__xss=3</script>" in preview_safe["raw"] and preview_safe["xss"] is None, preview_safe)
            back_to_chat(page)
            before_msgs = len(chat_state(page))
            queue_reply('危险内容 <img src=x onerror="window.__xss=2"> 与引用 [[x]]，再来一个 [[<img src=x>]]')
            send_message(page, "安全测试")
            reply = wait_reply(page, before_msgs)
            bubble_safe = page.evaluate(
                """() => ({
                    img: document.querySelectorAll('#cpMessages img, #cpMessages script').length,
                    xss: window.__xss ?? null,
                    text: [...document.querySelectorAll('#cpMessages .cp-bubble')].slice(-1)[0].innerText
                })"""
            )
            check("untrusted model content stays plain text and never executes in the chat", bubble_safe["img"] == 0 and bubble_safe["xss"] is None and '<img src=x onerror="window.__xss=2">' in bubble_safe["text"] and [c["id"] for c in reply["cites"]] == ["x"] and len(reply["invalids"]) == 1 and reply["invalids"][0]["text"] == "无法核验引用：<img src=x>", (bubble_safe, reply["invalids"]))

            before_msgs = len(chat_state(page))
            long_fake = "z" * 200
            queue_reply(f"正常 [[x]]，空引用 [[   ]]，超长伪造 [[{long_fake}]]，未闭合 [[x。")
            send_message(page, "引用边界")
            reply = wait_reply(page, before_msgs)
            inv = reply["invalids"]
            check("empty, over-160-char and unclosed citation syntax is handled without becoming clickable", len(reply["cites"]) == 1 and reply["cites"][0]["id"] == "x" and len(inv) == 2 and inv[0]["id"] == "空" and inv[0]["text"] == "无法核验引用：空" and len(inv[1]["id"]) == 40 and inv[1]["id"].endswith("…") and inv[1]["text"] == "无法核验引用：" + "z" * 39 + "…" and inv[1]["tag"] == "SPAN" and "[[x。" in reply["bubble"] and "未闭合" in reply["bubble"] and reply["meta"] == "已忽略 2 个无法核验的节点引用", (reply["cites"], inv, reply["meta"]))

            before_msgs = len(chat_state(page))
            queue_reply(
                "### 小结\n\n"
                "**粗体 [[x]]** 与 *斜体* 和 `[[bogus]] <b>code</b>`\n\n"
                "- 列表项 [[x]]\n\n"
                "> 引用 <img src=x onerror=\"window.__xss=5\">\n\n"
                "```json\n"
                "{\"cite\":\"[[bogus]]\",\"html\":\"<img src=x onerror='window.__xss=6'>\"}\n"
                "```\n\n"
                "正文 [[x]] 与 [[bogus]]。"
            )
            send_message(page, "Markdown 安全测试")
            reply = wait_reply(page, before_msgs)
            md_safe = page.evaluate(
                """() => {
                    const rows = [...document.querySelectorAll('#cpMessages .cp-msg')], row = rows[rows.length - 1];
                    const b = row.querySelector('.cp-bubble');
                    const code = b.querySelector('code.cp-md-code'), pre = b.querySelector('pre.cp-md-pre');
                    return {
                        h3: b.querySelector('h3') ? b.querySelector('h3').textContent : '',
                        strong: b.querySelectorAll('strong.cp-md-strong').length,
                        em: b.querySelectorAll('em.cp-md-em').length,
                        code: code ? code.textContent : '',
                        preLang: pre ? (pre.dataset.lang || '') : '',
                        preText: pre ? pre.textContent : '',
                        quote: b.querySelector('blockquote') ? b.querySelector('blockquote').textContent : '',
                        listItems: b.querySelectorAll('ul.cp-md-list li').length,
                        buttonsInCode: b.querySelectorAll('code .cp-cite, code .cp-cite-invalid, pre .cp-cite, pre .cp-cite-invalid').length,
                        bTags: document.querySelectorAll('#cpMessages b').length,
                        media: b.querySelectorAll('img,script').length,
                        xss: window.__xss ?? null,
                        text: b.textContent,
                    };
                }"""
            )
            check(
                "Markdown replies in the context flow render headings, emphasis, code, lists and quotes as safe DOM",
                md_safe["h3"] == "小结" and md_safe["strong"] >= 1 and md_safe["em"] == 1 and md_safe["listItems"] == 1
                and md_safe["code"] == "[[bogus]] <b>code</b>" and md_safe["preLang"] == "json"
                and "[[bogus]]" in md_safe["preText"] and "window.__xss=6" in md_safe["preText"]
                and "window.__xss=5" in md_safe["quote"] and md_safe["media"] == 0 and md_safe["bTags"] == 0 and md_safe["xss"] is None
                and "<b>code</b>" in md_safe["text"], md_safe,
            )
            check(
                "only citations outside Markdown code blocks are parsed; literal code citations are never counted as ignored",
                md_safe["buttonsInCode"] == 0 and [c["id"] for c in reply["cites"]] == ["x", "x", "x"]
                and [s["id"] for s in reply["invalids"]] == ["bogus"] and reply["meta"] == "已忽略 1 个无法核验的节点引用",
                (md_safe["buttonsInCode"], [c["id"] for c in reply["cites"]], [s["id"] for s in reply["invalids"]], reply["meta"]),
            )

            # ==================================================================
            # 8. Clicking a valid citation locates a collapsed deep target node
            # ==================================================================
            print("\n== citation click: locate, expand and select a collapsed node ==")
            page.evaluate("() => MindCanvas.load(JSON.parse(document.querySelector('#mindcanvas-data').textContent))")
            page.wait_for_timeout(550)
            default_md_before = page.evaluate("() => MindCanvas.toMarkdown()")
            back_to_chat(page)
            # Collapse all branches with the toolbar so the deep target is hidden.
            page.locator("#cpCloseBtn").click()
            page.wait_for_timeout(150)
            page.locator('#toolbar [data-act="collapse"]').click()
            page.wait_for_timeout(500)
            hidden_before = page.locator('.node[data-id="s3-e1"]').is_visible()
            page.locator("#copilotOrb").click()
            page.wait_for_timeout(200)
            check("deep target node s3-e1 starts hidden after collapsing all branches", hidden_before is False and state(page)["sel"] is None, hidden_before)
            open_ctx(page, "preview")
            st = ctx_state(page)
            check("collapsed branches do not shrink the full-KB context", st["summary"].startswith("全知识库 · 40 节点 · ") and "- id=s3-e1 | parent=s3-1 | role=node | title=" in st["raw"], st["summary"])
            page.screenshot(path=str(ART / "copilot-context-collapsed-preview.png"))
            back_to_chat(page)
            before_msgs = len(chat_state(page))
            queue_reply("【知识库依据】\n采集管道包含时间戳与时钟同步 [[s3-e1]]。\n【模型补充】\n无\n【推测与建议】\n无")
            send_message(page, "定位深节点")
            reply = wait_reply(page, before_msgs)
            check("reply citing a deep node in full-KB context creates a valid citation", len(reply["cites"]) == 1 and reply["cites"][0]["id"] == "s3-e1" and len(reply["invalids"]) == 0 and reply["meta"] == "", (reply["cites"], reply["meta"]))
            cite = page.locator('#cpMessages .cp-msg:last-child .cp-cite[data-node-id="s3-e1"]')
            check("target node is still hidden immediately before clicking the citation", cite.count() == 1 and page.locator('.node[data-id="s3-e1"]').is_visible() is False)
            cite.click()
            page.wait_for_timeout(500)
            stj = state(page)
            jump = page.evaluate(
                """() => {
                    const el = document.querySelector('.node[data-id="s3-e1"]');
                    const box = el ? el.getBoundingClientRect() : null;
                    const toast = document.querySelector('#toast');
                    const panel = document.querySelector('#copilotPanel');
                    return {
                        selClass: !!el && el.classList.contains('sel'),
                        visible: !!el && !!el.offsetParent || (!!box && box.width > 0 && box.height > 0),
                        box: box ? {left: box.left, top: box.top, right: box.right, bottom: box.bottom, width: box.width, height: box.height} : null,
                        toastCls: toast.className, toastText: toast.innerText,
                        readerTitle: document.querySelector('#rdTitle').innerText,
                        panelHidden: panel.hidden,
                        winW: innerWidth, winH: innerHeight,
                        ancestorCollapsed: (() => { const out = []; (function w(n, chain){ if (n.collapsed) out.push(n.id); (n.children || []).forEach(c => w(c, chain.concat(n.id))); })(MindCanvas.getData().root, []); return out; })(),
                    };
                }"""
            )
            check("clicking the citation selects the target, opens its reader and shows a toast", stj["sel"] == "s3-e1" and stj["focusId"] is None and stj["readerOpen"] is True and jump["selClass"] and jump["visible"] and "show" in jump["toastCls"] and jump["toastText"] == "已定位到节点：① 时间戳与时钟同步" and "时间戳与时钟同步" in jump["readerTitle"], (stj, jump))
            within = jump["box"] is not None and jump["box"]["left"] >= -1 and jump["box"]["top"] >= -1 and jump["box"]["right"] <= jump["winW"] + 1 and jump["box"]["bottom"] <= jump["winH"] + 1 and jump["box"]["width"] > 4 and jump["box"]["height"] > 4
            check("located target is expanded, on-screen and no longer behind a collapsed ancestor", within and all(nid not in jump["ancestorCollapsed"] for nid in ("s3", "s3-1", "root")) and jump["panelHidden"] is False, (jump["box"], jump["ancestorCollapsed"]))
            check("citation navigation does not alter the document's knowledge content", page.evaluate("() => MindCanvas.toMarkdown()") == default_md_before, "markdown changed after citation jump")
            check("citation jump updates the context bar to the newly selected single node", page.locator("#cpCtxSummary").inner_text().startswith("单节点「① 时间戳与时钟同步」 · "), page.locator("#cpCtxSummary").inner_text())

            # ==================================================================
            # 9. Desktop leak/error snapshot
            # ==================================================================
            print("\n== security, key leak and error checks ==")
            leak = page.evaluate(
                """() => ({
                    html: document.documentElement.outerHTML,
                    panel: document.querySelector('#copilotPanel').innerText,
                    data: JSON.stringify(MindCanvas.getData()),
                    exportHtml: MindCanvas.exportHTML(), svg: MindCanvas.exportSVG(),
                    md: MindCanvas.toMarkdownFull(), opml: MindCanvas.toOpml(),
                    ls: JSON.stringify(localStorage), ss: sessionStorage.getItem('mindcanvas.copilot.key'),
                    lsConfig: localStorage.getItem('mindcanvas.copilot.config')
                })"""
            )
            check("API key stays out of DOM/context preview/data/exports/localStorage and remains session-only", all(SECRET not in x for x in [leak["html"], leak["panel"], leak["data"], leak["exportHtml"], leak["svg"], leak["md"], leak["opml"], leak["ls"]]) and leak["ss"] == SECRET and SECRET not in leak["lsConfig"], "secret leaked on desktop")
            bodies = [json.dumps(r.get("body"), ensure_ascii=False) for r in post_requests()]
            check("mock service received context-bearing requests and no request body contains the key", len(bodies) >= 6 and all(SECRET not in b for b in bodies), len(bodies))
            check("all mock requests used the Chat Completions endpoint with Bearer auth", all(r["path"].endswith("/chat/completions") and r.get("authorization") == "Bearer " + SECRET for r in post_requests()), [r["path"] for r in post_requests()])
            ctx.close()

            # ==================================================================
            # 10. Dark theme context UI
            # ==================================================================
            print("\n== dark theme context UI ==")
            dctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            dpage = dctx.new_page()
            attach(dpage, "dark")
            dpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            dpage.wait_for_timeout(800)
            if dpage.evaluate("() => document.documentElement.dataset.theme") != "dark":
                dpage.locator('#toolbar [data-act="theme"]').click()
                dpage.wait_for_timeout(220)
            ensure_chat(dpage)
            open_ctx(dpage, "preview")
            dark_info = dpage.evaluate(
                """() => {
                    const panel = document.querySelector('#copilotPanel'), view = document.querySelector('#cpContextView');
                    const chip = document.querySelector('#cpCtxOptAuto'), item = document.querySelector('#cpPreviewList .cp-pv-item');
                    const p = panel.getBoundingClientRect(), v = view.getBoundingClientRect();
                    const cs = getComputedStyle(panel), chipCs = chip ? getComputedStyle(chip) : null;
                    return {
                        theme: document.documentElement.dataset.theme,
                        ev: cs.getPropertyValue('--cp-ev').trim(), add: cs.getPropertyValue('--cp-add').trim(), guess: cs.getPropertyValue('--cp-guess').trim(),
                        panelBg: cs.backgroundColor, chipBg: chipCs ? chipCs.backgroundColor : '', chipBorder: chipCs ? chipCs.borderColor : '',
                        itemBg: item ? getComputedStyle(item).backgroundColor : '',
                        inside: v.left >= p.left - 1 && v.right <= p.right + 1 && v.top >= p.top - 1 && v.bottom <= p.bottom + 1,
                        summary: document.querySelector('#cpCtxSummary').innerText,
                        modeOn: document.querySelector('#cpCtxOptAuto').classList.contains('on'),
                        items: document.querySelectorAll('#cpPreviewList .cp-pv-item').length,
                    };
                }"""
            )
            check("dark theme applies dark Copilot section variables to the context view", dark_info["theme"] == "dark" and dark_info["ev"] == "#5eead4" and dark_info["add"] == "#93c5fd" and dark_info["guess"] == "#fcd34d" and dark_info["inside"] and dark_info["modeOn"] and dark_info["items"] == 40, dark_info)
            dpage.screenshot(path=str(ART / "copilot-context-dark.png"))
            dctx.close()

            # ==================================================================
            # 11. Mobile: context preview fits viewport, citation closes panel
            # ==================================================================
            print("\n== mobile context UI and citation navigation ==")
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, offline=False, is_mobile=True, has_touch=True)
            mpage = mctx.new_page()
            attach(mpage, "mobile")
            mpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            mpage.wait_for_timeout(800)
            configure(mpage, base_url, SECRET, "mock-model")
            check("mobile panel configured against mock API", "mock-model" in mpage.locator("#cpModelLabel").inner_text(), mpage.locator("#cpModelLabel").inner_text())
            ensure_chat(mpage)
            mbar = mpage.evaluate(
                """() => { const bar = document.querySelector('#cpContextBar'), panel = document.querySelector('#copilotPanel');
                    const b = bar.getBoundingClientRect(), p = panel.getBoundingClientRect();
                    return {summary: document.querySelector('#cpCtxSummary').innerText, bar: {l:b.left, t:b.top, r:b.right, b:b.bottom}, panel: {l:p.left, t:p.top, r:p.right, b:p.bottom, w:innerWidth, h:innerHeight}}; }"""
            )
            check("mobile source bar fits the panel with a useful summary", mbar["summary"].startswith("全知识库 · 40 节点 · ") and mbar["bar"]["l"] >= mbar["panel"]["l"] - 1 and mbar["bar"]["r"] <= mbar["panel"]["r"] + 1 and mbar["panel"]["r"] <= mbar["panel"]["w"] + 1 and mbar["panel"]["b"] <= mbar["panel"]["h"] + 1, mbar)
            open_ctx(mpage, "preview")
            ms = ctx_state(mpage)
            check("mobile context view stays inside the viewport/panel and is scrollable", (not ms["contextHidden"]) and ms["viewRect"]["left"] >= -1 and ms["viewRect"]["right"] <= ms["winW"] + 1 and ms["viewRect"]["top"] >= -1 and ms["viewRect"]["bottom"] <= ms["winH"] + 1 and ms["viewRect"]["width"] > 0 and ms["bodyScroll"]["scrollHeight"] > ms["bodyScroll"]["clientHeight"] and ms["autoChecked"] and ms["items"] and len(ms["items"]) == 40, ms)
            mpage.evaluate("() => { const b = document.querySelector('#cpContextView .cp-ctx-body'); if (b) b.scrollTop = 0; }")
            mpage.locator("#cpCtxModeBranch").check()
            mpage.wait_for_timeout(240)
            mpage.locator("#cpBranchSelect").select_option("s1")
            mpage.wait_for_timeout(260)
            ms2 = ctx_state(mpage)
            mm_rects = mpage.evaluate(
                """() => { const s = document.querySelector('#cpBranchSelect').getBoundingClientRect(), v = document.querySelector('#cpContextView').getBoundingClientRect(), p = document.querySelector('#copilotPanel').getBoundingClientRect(); return {select:{l:s.left,r:s.right,w:s.width}, view:{l:v.left,r:v.right}, panel:{l:p.left,r:p.right}}; }"""
            )
            check("mobile branch selector works and keeps the selected branch summary", ms2["branchChecked"] and (not ms2["branchHidden"]) and ms2["summary"].startswith("章节 / 分支「§1 概览：从监控到可观测性」 · ") and mm_rects["select"]["l"] >= mm_rects["panel"]["l"] - 1 and mm_rects["select"]["r"] <= mm_rects["panel"]["r"] + 1 and mm_rects["select"]["w"] > 80, (ms2["summary"], mm_rects))
            mpage.evaluate("() => { const b = document.querySelector('#cpContextView .cp-ctx-body'); if (b) b.scrollTop = 0; }")
            mpage.screenshot(path=str(ART / "copilot-context-mobile.png"))
            mpage.locator("#cpCtxModeAuto").check()
            mpage.wait_for_timeout(220)
            back_to_chat(mpage)
            before_msgs = len(chat_state(mpage))
            queue_reply("【知识库依据】\n指标方法来自黄金信号 [[s2]]。\n【模型补充】\n无\n【推测与建议】\n无")
            send_message(mpage, "移动端定位")
            reply = wait_reply(mpage, before_msgs)
            check("mobile answer renders a valid citation button for s2", [c["id"] for c in reply["cites"]] == ["s2"] and reply["invalids"] == [] and reply["meta"] == "" and [s["head"] for s in reply["sections"]] == ["知识库依据", "模型补充", "推测与建议"], reply)
            mpage.locator('#cpMessages .cp-msg:last-child .cp-cite[data-node-id="s2"]').click()
            mpage.wait_for_timeout(500)
            mst = state(mpage)
            mj = mpage.evaluate(
                """() => ({panelHidden: document.querySelector('#copilotPanel').hidden,
                    selClass: !!document.querySelector('.node[data-id="s2"].sel'),
                    visible: !!document.querySelector('.node[data-id="s2"]') && document.querySelector('.node[data-id="s2"]').getBoundingClientRect().width > 0,
                    toast: document.querySelector('#toast').className + '|' + document.querySelector('#toast').innerText,
                    readerTitle: document.querySelector('#rdTitle').innerText})"""
            )
            check("mobile citation click locates/selects the target and closes the Copilot panel", mst["sel"] == "s2" and mj["panelHidden"] and mj["selClass"] and mj["visible"] and "show" in mj["toast"] and mj["toast"].endswith("已定位到节点：§2 指标与 PromQL 基础") and "§2 指标与 PromQL 基础" in mj["readerTitle"], (mst["sel"], mj))
            mleak = mpage.evaluate(
                """() => ({html: document.documentElement.outerHTML, data: JSON.stringify(MindCanvas.getData()),
                    exportHtml: MindCanvas.exportHTML(), svg: MindCanvas.exportSVG(), md: MindCanvas.toMarkdownFull(), opml: MindCanvas.toOpml(),
                    ls: JSON.stringify(localStorage), ss: sessionStorage.getItem('mindcanvas.copilot.key')})"""
            )
            check("mobile flow leaks no API key into DOM/data/exports/localStorage", all(SECRET not in x for x in [mleak["html"], mleak["data"], mleak["exportHtml"], mleak["svg"], mleak["md"], mleak["opml"], mleak["ls"]]) and mleak["ss"] == SECRET, "secret leaked on mobile")
            mctx.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()

    # ------------------------------------------------------------------
    # Global logs/errors/secret checks
    # ------------------------------------------------------------------
    serious_errors = [e for e in page_errors if "favicon" not in e.lower()]
    check("no uncaught page errors across all Phase 2 context scenarios", not serious_errors, serious_errors[:3])
    secret_logs = [(tag, typ, text) for tag, typ, text in console_logs if SECRET in text]
    check("API key never appears in console output during context scenarios", not secret_logs, secret_logs[:3])

    passed = sum(1 for _, c, _ in checks if c)
    failed = len(checks) - passed
    print(f"\nCOPILOT CONTEXT RESULT: {passed} passed, {failed} failed")
    print(f"artifacts: {ART}")
    if failed:
        print("failed checks:")
        for name, ok, detail in checks:
            if not ok:
                print(f" - {name}: {detail[:500]}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
