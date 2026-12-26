#!/usr/bin/env python3
"""Browser acceptance tests for the MindCanvas Knowledge Copilot (Phase 1).

Runs the real single-file ``mindcanvas.html`` in headless Chrome/Edge. Covers
the fixed top-left Orb, collapsible native panel, empty/loading/error states,
in-panel API settings validation and persistence, session-only API key
handling, mocked OpenAI-compatible SSE transport (including chunk splitting,
stop/cancel, non-SSE, EOF without [DONE], server errors and CORS failures),
theme/responsive layouts, and key-leak checks across data/exports/storage/logs.

Usage:
    python -X utf8 tests/copilot.py
    python -X utf8 tests/copilot.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/copilot.py
"""
from __future__ import annotations

import argparse
import base64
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
    """Threaded OpenAI-compatible mock supporting CORS preflight and SSE."""
    state = {"requests": [], "lock": threading.Lock()}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _record(self, rec):
            with state["lock"]:
                state["requests"].append(rec)

        def _cors(self):
            if self.path.startswith("/nocors"):
                return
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

        def _normal_parts(self):
            # Deliberately split a JSON object across two `data:` lines, use CRLF,
            # include a comment line, and mix Chinese text split by byte slices.
            part1 = 'data: {"choices":[{"delta":\r\ndata: {"content":"你好"}}]}\r\n\r\n'.encode("utf-8")
            part2 = ': keep-alive\r\ndata: {"choices":[{"delta":{"content":"，世界"}}]}\r\n\r\n'.encode("utf-8")
            part3 = b"data: [DONE]\r\n\r\n"
            return [part1, part2, part3]

        def _write_normal(self, slice_size=7):
            data = b"".join(self._normal_parts())
            if slice_size:
                for i in range(0, len(data), slice_size):
                    self._chunk(data[i:i + slice_size])
                    time.sleep(0.01)
            else:
                self._chunk(data)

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

            messages = body.get("messages") if isinstance(body, dict) else []
            last = ""
            for m in reversed(messages or []):
                if isinstance(m, dict) and m.get("role") == "user":
                    last = str(m.get("content", ""))
                    break

            if last.startswith("JSON"):
                self._send_json(200, {"choices": [{"message": {"content": "not stream"}}]})
                return
            if last.startswith("HTTPERROR"):
                key = self.headers.get("Authorization", "").replace("Bearer ", "")
                self._send_json(401, {"error": {"message": f"invalid api key {key}", "type": "authentication_error"}})
                return
            if last.startswith("MODELERROR"):
                self._send_json(400, {"error": {"message": "The supported API model names are deepseek-flash, deepseek-v4-pro, but you passed bad-model.", "type": "invalid_request_error", "code": "invalid_request_error"}})
                return
            if last.startswith("ENDPOINT404"):
                self._send_json(404, {"error": {"message": "not found"}})
                return
            if last.startswith("RATELIMIT"):
                self._send_json(429, {"error": {"message": "rate limit reached"}})
                return
            if last.startswith("UPSTREAM502"):
                self._send_json(502, {"error": {"message": "bad gateway"}})
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self._cors()
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                if last.startswith("WAITLOAD"):
                    time.sleep(0.7)
                    self._write_normal()
                elif last.startswith("REASONING"):
                    self._chunk('data: {"choices":[{"delta":{"reasoning_content":"仅用于验证的推理内容"},"finish_reason":null}]}\n\n'.encode("utf-8"))
                    time.sleep(0.55)
                    self._chunk('data: {"choices":[{"delta":{"content":"思考后的"},"finish_reason":null}]}\n\n'.encode("utf-8"))
                    time.sleep(0.55)
                    self._chunk('data: {"choices":[{"delta":{"content":"回答"},"finish_reason":"stop"}]}\n\n'.encode("utf-8"))
                    self._chunk(b"data: [DONE]\n\n")
                elif last.startswith("SLOW"):
                    self._chunk('data: {"choices":[{"delta":{"content":"正在思考"}}]}\n\n'.encode("utf-8"))
                    time.sleep(1.2)
                    self._chunk('data: {"choices":[{"delta":{"content":"完成"}}]}\n\ndata: [DONE]\n\n'.encode("utf-8"))
                elif last.startswith("NODONE"):
                    self._chunk('data: {"choices":[{"delta":{"content":"半截答案"}}]}\n\n'.encode("utf-8"))
                elif last.startswith("SSEERROR"):
                    self._chunk('data: {"error":{"message":"upstream exploded"}}\n\n'.encode("utf-8"))
                    self._chunk(b"data: [DONE]\n\n")
                elif last.startswith("BADJSON"):
                    self._chunk(b"data: {not-json}\n\n")
                elif last.startswith("EMPTY"):
                    self._chunk(b"data: [DONE]\n\n")
                elif last.startswith("MARKDOWN"):
                    md_parts = [
                        "# 标题一\n\n**粗体** 与 *斜体* 和 `[[s1]] <b>code</b>`\n\n",
                        "- 列表一 [[s1]]\n- 列表二\n\n> 引用 <img src=x onerror=\"window.__xss=1\">\n\n",
                        "```python\nprint('[[s1]]', '<img src=x onerror=\"window.__xss=2\">', 'long-code-token-0123456789abcdefghijklmnopqrstuvwxyz-0123456789abcdefghijklmnopqrstuvwxyz')\n```\n\n",
                        "正文引用 [[s1]]，普通文本 <b>raw</b> 与 <script>window.__xss=3</script>，无法核验 [[ghost-node-with-an-extremely-long-identifier-that-must-wrap-inside-the-bubble-0123456789abcdefghijklmnopqrstuvwxyz]]",
                    ]
                    for part in md_parts:
                        self._chunk(('data: ' + json.dumps({"choices": [{"delta": {"content": part}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                        time.sleep(0.05)
                    self._chunk(b"data: [DONE]\n\n")
                elif last.startswith("SCROLL"):
                    lines = "\n\n".join(f"滚动行 {i}：" + "内容" * 12 for i in range(1, 26))
                    self._chunk(('data: ' + json.dumps({"choices": [{"delta": {"content": lines}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    time.sleep(0.9)
                    self._chunk(('data: ' + json.dumps({"choices": [{"delta": {"content": "\n\n末尾内容"}}]}, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self._chunk(b"data: [DONE]\n\n")
                else:
                    self._write_normal()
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
    nocors_url = f"http://127.0.0.1:{port}/nocors/v1"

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

    def poll(fn, pred, desc: str, timeout: float = 10.0, interval: float = 0.06):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            last = fn()
            if pred(last):
                return last
            time.sleep(interval)
        raise AssertionError(f"timeout waiting for {desc}; last={last!r}")

    def rect(page, selector: str) -> dict | None:
        return page.evaluate(
            """(sel) => { const el = document.querySelector(sel); if (!el) return null;
                const r = el.getBoundingClientRect();
                return {left:r.left, top:r.top, right:r.right, bottom:r.bottom, width:r.width, height:r.height}; }""",
            selector,
        )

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

    def wait_idle(page, timeout: float = 10.0) -> None:
        poll(lambda: page.locator("#cpStop").is_hidden(), bool, "generation idle", timeout=timeout)

    def last_assistant_state(page) -> dict | None:
        ms = messages(page)
        return ms[-1] if ms and ms[-1]["role"] == "assistant" else None

    def orb_info(page) -> dict:
        return page.evaluate(
            """() => {
                const o = document.querySelector('#copilotOrb'), core = o.querySelector('.cp-orb-core'), halo = o.querySelector('.cp-orb-halo');
                const c = getComputedStyle(core), h = getComputedStyle(halo);
                return {state: o.dataset.state, anim: c.animationName, haloAnim: h.animationName, haloBg: h.backgroundImage,
                    haloOpacity: h.opacity, haloFilter: h.filter, coreFilter: c.filter, color: c.backgroundColor, transform: getComputedStyle(o).transform,
                    status: document.querySelector('#cpOrbStatus')?.textContent || '', expanded: o.getAttribute('aria-expanded')};
            }"""
        )

    def wait_last_assistant(page, pred, desc: str, timeout: float = 10.0) -> dict:
        return poll(lambda: last_assistant_state(page), lambda m: bool(m) and pred(m), desc, timeout=timeout)

    def open_panel(page) -> None:
        if page.locator("#copilotPanel").is_hidden():
            page.locator("#copilotOrb").click()
            page.wait_for_timeout(180)

    def configure(page, base: str, key: str, model: str, screenshot: Path | None = None) -> None:
        open_panel(page)
        if page.locator("#cpSettingsView").is_hidden():
            page.locator("#cpSettingsBtn").click()
            page.wait_for_timeout(100)
        page.locator("#cpBaseUrl").fill(base)
        page.locator("#cpApiKey").fill(key)
        page.locator("#cpModel").fill(model)
        if screenshot is not None:
            page.screenshot(path=str(screenshot))
        page.locator("#cpSettingsSave").click()
        page.wait_for_timeout(150)

    def send(page, text: str) -> None:
        page.locator("#cpInput").fill(text)
        page.locator("#cpInput").press("Enter")

    def send_and_expect_error(page, text: str, timeout: float = 10.0) -> dict:
        before = len(messages(page))
        send(page, text)
        poll(lambda: len(messages(page)), lambda n: n >= before + 2, f"error turn for {text}", timeout=timeout)
        m = wait_last_assistant(page, lambda x: x["error"] and bool(x["meta"]), f"error state for {text}", timeout=timeout)
        wait_idle(page, timeout=timeout)
        return m

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)

            # ------------------------------------------------------------------
            # 1. Offline desktop: Orb/panel UI, settings, themes, geometry, leak
            # ------------------------------------------------------------------
            print("== offline desktop: Orb, panel, settings, theme, stability ==")
            ctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            page = ctx.new_page()
            attach(page, "offline-desktop")
            page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            page.wait_for_timeout(800)

            init = page.evaluate(
                """() => {
                    const orb = document.querySelector('#copilotOrb'), dock = document.querySelector('#copilotDock');
                    const panel = document.querySelector('#copilotPanel'), tb = document.querySelector('#toolbar');
                    const r = orb.getBoundingClientRect(), p = panel.getBoundingClientRect(), t = tb.getBoundingClientRect();
                    const cs = el => getComputedStyle(el);
                    const haloEl = orb.querySelector('.cp-orb-halo'), ringEl = orb.querySelector('.cp-orb-ring'), coreEl = orb.querySelector('.cp-orb-core');
                    const core = cs(coreEl), ds = cs(dock);
                    const waveA = orb.querySelector('.cp-orb-wave-a'), waveB = orb.querySelector('.cp-orb-wave-b'), waveC = orb.querySelector('.cp-orb-wave-c');
                    const cloud = orb.querySelector('.cp-orb-cloud'), refract = orb.querySelector('.cp-orb-refract'), sheen = orb.querySelector('.cp-orb-sheen');
                    const liquid = [waveA, waveB, waveC];
                    const anims = orb.getAnimations({subtree: true});
                    return {
                        dockPos: ds.position, dockZ: ds.zIndex,
                        orb: {left:r.left, top:r.top, right:r.right, bottom:r.bottom, width:r.width, height:r.height},
                        panelHidden: panel.hidden, panelW: p.width,
                        expanded: orb.getAttribute('aria-expanded'), controls: orb.getAttribute('aria-controls'),
                        inStage: !!orb.closest('#stage'), inSvg: !!orb.closest('#svg'),
                        bg: core.backgroundImage, radius: cs(orb).borderRadius, coreRadius: core.borderRadius, anim: core.animationName, animDur: core.animationDuration, animIter: core.animationIterationCount,
                        shadow: core.boxShadow, state: orb.dataset.state, status: document.querySelector('#cpOrbStatus')?.textContent || '',
                        pieces: {halo: !!haloEl, ring: !!ringEl, core: !!coreEl, waves: liquid.every(Boolean), cloud: !!cloud, refract: !!refract, sheen: !!sheen},
                        iconCount: orb.querySelectorAll('svg,[data-icon]').length, orbText: (orb.innerText || '').trim(),
                        haloAnim: haloEl ? cs(haloEl).animationName : '', haloDur: haloEl ? cs(haloEl).animationDuration : '', haloBg: haloEl ? cs(haloEl).backgroundImage : '', haloFilter: haloEl ? cs(haloEl).filter : '',
                        ringAnim: ringEl ? cs(ringEl).animationName : '', ringDur: ringEl ? cs(ringEl).animationDuration : '', ringBg: ringEl ? cs(ringEl).backgroundImage : '', ringMask: ringEl ? (cs(ringEl).webkitMaskImage || cs(ringEl).maskImage || '') : '',
                        waveAnims: liquid.map(el => cs(el).animationName), waveDurs: liquid.map(el => cs(el).animationDuration),
                        waveBgs: liquid.map(el => cs(el).backgroundImage), waveBlur: waveA ? cs(waveA).filter : '', waveMix: waveA ? cs(waveA).mixBlendMode : '',
                        cloudAnim: cloud ? cs(cloud).animationName : '', cloudDur: cloud ? cs(cloud).animationDuration : '', cloudBg: cloud ? cs(cloud).backgroundImage : '', cloudRibbon: cloud ? getComputedStyle(cloud, '::before').backgroundImage : '', cloudWave: cloud ? getComputedStyle(cloud, '::after').backgroundImage : '',
                        refractAnim: refract ? cs(refract).animationName : '', refractBg: refract ? cs(refract).backgroundImage : '',
                        sheenAnim: sheen ? cs(sheen).animationName : '', sheenBg: sheen ? cs(sheen).backgroundImage : '', sheenMix: sheen ? cs(sheen).mixBlendMode : '',
                        running: anims.length, playStates: anims.map(a => a.playState), animDurs: anims.map(a => a.effect.getTiming().duration),
                        toolbar: {left:t.left, top:t.top, right:t.right, bottom:t.bottom, width:t.width},
                        config: localStorage.getItem('mindcanvas.copilot.config'),
                        sessionKey: sessionStorage.getItem('mindcanvas.copilot.key'),
                        modules: {orb: document.querySelectorAll('#copilotDock .cp-orb').length, panel: document.querySelectorAll('#copilotPanel').length},
                        role: panel.getAttribute('role'), ariaModal: panel.getAttribute('aria-modal')
                    };
                }"""
            )
            check("Orb dock is fixed outside SVG/stage at top-left", init["dockPos"] == "fixed" and not init["inStage"] and not init["inSvg"] and init["orb"]["left"] <= 20 and init["orb"]["top"] <= 20, init)
            liquid_durs = [float(x.rstrip("s")) for x in init["waveDurs"] + [init["cloudDur"]]]
            check("Orb core is an irregular round blue-purple-cyan liquid glass body with breathing", init["radius"] == "50%" and "/" in init["coreRadius"] and init["coreRadius"] != "50%" and init["orb"]["width"] == init["orb"]["height"] == 46 and "radial-gradient" in init["bg"] and "linear-gradient" in init["bg"] and all(c in init["bg"] for c in ("rgb(79, 70, 229)", "rgb(37, 99, 235)", "rgb(34, 211, 238)")) and init["bg"].count("radial-gradient") >= 4 and init["anim"] == "cpBreath" and init["animDur"] == "5.2s" and init["animIter"] == "infinite" and init["shadow"].count("rgba") >= 6 and init["shadow"].count("inset") >= 3, {"bg": init["bg"], "shadow": init["shadow"], "coreRadius": init["coreRadius"]})
            check("Liquid Orb layers provide cloud, flowing waves, refraction, specular sheen, halo and rim without icons or text", all(init["pieces"].values()) and init["iconCount"] == 0 and init["orbText"] == "" and init["waveAnims"] == ["cpOrbFlowA", "cpOrbFlowB", "cpOrbFlowC"] and all("radial-gradient" in b for b in init["waveBgs"]) and all(k in " ".join(init["waveBgs"]) for k in ("129, 140, 248", "34, 211, 238", "168, 85, 247")) and "blur" in init["waveBlur"] and init["waveMix"] == "normal" and init["cloudAnim"] == "cpOrbCloud" and "radial-gradient" in init["cloudBg"] and "linear-gradient" in init["cloudRibbon"] and "linear-gradient" in init["cloudWave"] and init["refractAnim"] == "cpOrbRefract" and "radial-gradient" in init["refractBg"] and init["sheenAnim"] == "cpOrbSheen" and "radial-gradient" in init["sheenBg"] and init["sheenMix"] == "screen" and "cpOrbHalo" in init["haloAnim"] and init["haloBg"].count("radial-gradient") >= 3 and "blur" in init["haloFilter"] and "cpOrbAura" in init["ringAnim"] and "conic-gradient" in init["ringBg"] and "radial-gradient" in init["ringMask"], init)
            check("Orb animations are continuous, unsynchronized, and breathing/liquid periods stay in the natural range", init["running"] >= 9 and all(s == "running" for s in init["playStates"]) and len(set(init["animDurs"])) >= 6 and 4 <= float(init["animDur"].rstrip("s")) <= 6 and all(8 <= d <= 12 for d in liquid_durs) and len(set(liquid_durs)) == 4 and float(init["haloDur"].rstrip("s")) != float(init["animDur"].rstrip("s")), {"durs": init["animDurs"], "liquid": liquid_durs})
            motion = page.evaluate(
                """async () => {
                    const orb = document.querySelector('#copilotOrb'), core = orb.querySelector('.cp-orb-core'), halo = orb.querySelector('.cp-orb-halo'), wave = orb.querySelector('.cp-orb-wave-a');
                    const snap = () => { const r = core.getBoundingClientRect(); return {core: getComputedStyle(core).transform, wave: getComputedStyle(wave).transform, haloOpacity: getComputedStyle(halo).opacity, haloTransform: getComputedStyle(halo).transform, w: r.width, h: r.height}; };
                    const first = snap();
                    await new Promise(resolve => setTimeout(resolve, 700));
                    return {first, second: snap()};
                }"""
            )
            check("Orb actually breathes, flows and shifts its glow over time while keeping a round silhouette", motion["first"]["core"] != motion["second"]["core"] and motion["first"]["wave"] != motion["second"]["wave"] and motion["first"]["haloOpacity"] != motion["second"]["haloOpacity"] and motion["first"]["haloTransform"] != motion["second"]["haloTransform"] and all(0.9 <= m["w"] / m["h"] <= 1.1 and 43 <= m["w"] <= 49 and 43 <= m["h"] <= 49 for m in (motion["first"], motion["second"])), motion)
            check("Liquid Orb starts idle with accessible live status", init["state"] == "idle" and init["status"] == "" and init["expanded"] == "false", (init["state"], init["status"]))
            orb_box = init["orb"]
            page.mouse.move(orb_box["left"] + orb_box["width"] / 2, orb_box["top"] + orb_box["height"] / 2)
            page.wait_for_timeout(360)
            hover = orb_info(page)
            check("Liquid Orb shows a distinct hover lift/glow while staying idle", hover["state"] == "idle" and "matrix" in hover["transform"] and "blur(10px)" in hover["haloFilter"] and "brightness" in hover["coreFilter"], hover)
            page.mouse.move(900, 300); page.wait_for_timeout(260)
            check("Orb keeps a clear gap from the desktop toolbar", init["toolbar"]["left"] - init["orb"]["right"] >= 24, init["toolbar"])
            check("panel is collapsed by default with ARIA linkage", init["panelHidden"] and init["expanded"] == "false" and init["controls"] == "copilotPanel" and init["modules"]["panel"] == 1, init)
            check("panel is a non-modal dialog and Copilot starts unconfigured", init["role"] == "dialog" and init["ariaModal"] == "false" and init["config"] is None and init["sessionKey"] is None, init)

            page.locator("#copilotOrb").click()
            page.wait_for_function("() => { const p = document.querySelector('#copilotPanel'); return p && !p.hidden && p.getAnimations().every(a => a.playState !== 'running'); }", timeout=3000)
            page.wait_for_timeout(40)
            orb_r = rect(page, "#copilotOrb")
            panel_r = rect(page, "#copilotPanel")
            opened = page.evaluate(
                """() => {
                    const tb = document.querySelector('#toolbar').getBoundingClientRect();
                    const cs = el => { const e = document.querySelector(el); return {hidden: e.hidden, vis: !!(e.offsetWidth || e.offsetHeight), text: (e.innerText || '').trim()}; };
                    const panel = document.querySelector('#copilotPanel'), csPanel = getComputedStyle(panel);
                    const send = document.querySelector('#cpSend'), stop = document.querySelector('#cpStop');
                    return {
                        panelHidden: panel.hidden, expanded: document.querySelector('#copilotOrb').getAttribute('aria-expanded'),
                        toolbar: {left:tb.left, top:tb.top, right:tb.right, bottom:tb.bottom},
                        empty: cs('#cpEmpty'), emptyText: document.querySelector('#cpEmptyText').textContent.trim(),
                        emptySettings: cs('#cpEmptySettings'), headerSettings: cs('#cpSettingsBtn'), close: cs('#cpCloseBtn'),
                        input: cs('#cpInput'), send: {hidden: send.hidden, vis: !!send.offsetWidth, disabled: send.disabled},
                        stop: cs('#cpStop'), chatView: cs('#cpChatView'), settingsView: cs('#cpSettingsView'),
                        panelBg: csPanel.backgroundColor, backdrop: csPanel.backdropFilter, panelZ: csPanel.zIndex
                    };
                }"""
            )
            check("clicking Orb expands panel down-right of Orb within viewport", not opened["panelHidden"] and opened["expanded"] == "true" and panel_r["left"] >= orb_r["left"] - 1 and panel_r["top"] >= orb_r["bottom"] - 1 and panel_r["right"] <= 1400 and panel_r["bottom"] <= 900, (orb_r, panel_r))
            check("panel respects desktop toolbar row and uses glass card surface", panel_r["top"] >= opened["toolbar"]["bottom"] and panel_r["top"] - opened["toolbar"]["bottom"] >= 6 and "0.96" in opened["panelBg"] and "blur" in opened["backdrop"], opened)
            check("empty state is helpful and settings entry lives inside panel", opened["empty"]["vis"] and len(opened["emptyText"]) >= 20 and opened["emptySettings"]["vis"] and opened["headerSettings"]["vis"] and opened["close"]["vis"], opened)
            check("composer starts empty: send disabled, stop hidden", opened["input"]["vis"] and opened["send"]["disabled"] and opened["stop"]["hidden"] and opened["chatView"]["vis"] and opened["settingsView"]["hidden"], opened)
            page.wait_for_timeout(560)  # let the six-card deal animation settle before the artifact screenshot
            page.screenshot(path=str(ART / "copilot-desktop-light.png"))

            page.locator("#cpInput").fill("测试输入")
            send_enabled = not page.locator("#cpSend").is_disabled()
            page.locator("#cpInput").fill("")
            send_disabled = page.locator("#cpSend").is_disabled()
            check("send button tracks input and clears disabled state when text exists", send_enabled and send_disabled, (send_enabled, send_disabled))

            # Typing in the panel must not trigger canvas editing or global shortcuts.
            page.evaluate("() => MindCanvas.select('s1')"); page.wait_for_timeout(350)
            first_text = page.evaluate("() => MindCanvas.getData().root.children.find(c => c.id === 's1').text")
            page.locator("#cpInput").click()
            page.locator("#cpInput").fill("abc")
            page.keyboard.press("Control+f")
            page.wait_for_timeout(120)
            shortcut_state = page.evaluate(
                """() => ({searchHidden: document.querySelector('#searchbar').hidden, input: document.querySelector('#cpInput').value,
                    sel: MindCanvas.getState().sel, nodes: MindCanvas.getState().nodes, dirty: MindCanvas.getState().dirty,
                    text: MindCanvas.getData().root.children.find(c => c.id === 's1').text})"""
            )
            page.keyboard.press("Backspace")
            after_backspace = page.locator("#cpInput").input_value()
            check("panel keys stay local: Ctrl+F/Backspace do not open search or edit/delete nodes", shortcut_state["searchHidden"] and shortcut_state["input"] == "abc" and shortcut_state["sel"] == "s1" and shortcut_state["nodes"] == 40 and shortcut_state["dirty"] is False and shortcut_state["text"] == first_text and after_backspace == "ab", (shortcut_state, after_backspace))
            page.locator("#cpInput").fill("")
            page.keyboard.press("Escape"); page.wait_for_timeout(180)  # closes Copilot first, reader stays until next Esc
            page.keyboard.press("Escape"); page.wait_for_timeout(180)
            check("reader/selection remain usable after closing Copilot with Escape", page.evaluate("() => ({sel: MindCanvas.getState().sel, readerHidden: document.querySelector('#reader').getAttribute('aria-hidden')})")["sel"] is None)
            page.locator("#copilotOrb").click(); page.wait_for_timeout(180)

            # Escape closes with focus back on Orb; toggle and header close also work.
            page.keyboard.press("Escape")
            page.wait_for_timeout(180)
            esc_state = page.evaluate("() => ({hidden: document.querySelector('#copilotPanel').hidden, expanded: document.querySelector('#copilotOrb').getAttribute('aria-expanded'), active: document.activeElement.id})")
            check("Escape closes open panel and restores focus to Orb", esc_state["hidden"] and esc_state["expanded"] == "false" and esc_state["active"] == "copilotOrb", esc_state)
            page.locator("#copilotOrb").click(); page.wait_for_timeout(220)
            page.locator("#cpCloseBtn").click(); page.wait_for_timeout(180)
            closed_state = page.evaluate("() => ({hidden: document.querySelector('#copilotPanel').hidden, expanded: document.querySelector('#copilotOrb').getAttribute('aria-expanded'), active: document.activeElement.id})")
            check("header close button closes panel and restores focus", closed_state["hidden"] and closed_state["expanded"] == "false" and closed_state["active"] == "copilotOrb", closed_state)
            page.locator("#copilotOrb").click(); page.wait_for_timeout(160)
            page.locator("#copilotOrb").click(); page.wait_for_timeout(160)
            check("clicking Orb again toggles the panel closed", page.locator("#copilotPanel").is_hidden())
            page.locator("#copilotOrb").click(); page.wait_for_timeout(180)

            # Settings validation.
            page.locator("#cpSettingsBtn").click(); page.wait_for_timeout(180)
            sv0 = page.evaluate("() => ({settingsVis: !document.querySelector('#cpSettingsView').hidden, chatHidden: document.querySelector('#cpChatView').hidden, pressed: document.querySelector('#cpSettingsBtn').getAttribute('aria-pressed'), active: document.activeElement.id})")
            check("in-panel API settings view opens and focuses Base URL", sv0["settingsVis"] and sv0["chatHidden"] and sv0["pressed"] == "true" and sv0["active"] == "cpBaseUrl", sv0)

            page.locator("#cpSettingsSave").click(); page.wait_for_timeout(80)
            msg_empty = page.locator("#cpSettingsMsg").inner_text()
            page.locator("#cpBaseUrl").fill("ftp://example.com/v1")
            page.locator("#cpApiKey").fill("sk-test-key")
            page.locator("#cpModel").fill("m")
            page.locator("#cpSettingsSave").click(); page.wait_for_timeout(80)
            msg_proto = page.locator("#cpSettingsMsg").inner_text()
            page.locator("#cpBaseUrl").fill("not a url")
            page.locator("#cpSettingsSave").click(); page.wait_for_timeout(80)
            msg_url = page.locator("#cpSettingsMsg").inner_text()
            page.locator("#cpBaseUrl").fill("https://api.example.com/v1")
            page.locator("#cpApiKey").fill("")
            page.locator("#cpSettingsSave").click(); page.wait_for_timeout(80)
            msg_key = page.locator("#cpSettingsMsg").inner_text()
            page.locator("#cpApiKey").fill(SECRET)
            page.locator("#cpModel").fill("")
            page.locator("#cpSettingsSave").click(); page.wait_for_timeout(80)
            msg_model = page.locator("#cpSettingsMsg").inner_text()
            check("settings validation catches missing/invalid Base URL, API Key and Model", "Base URL" in msg_empty and ("http" in msg_proto and "Base URL" in msg_proto) and "Base URL" in msg_url and "API Key" in msg_key and "Model" in msg_model, (msg_empty, msg_proto, msg_url, msg_key, msg_model))
            unsaved = page.evaluate("() => ({config: localStorage.getItem('mindcanvas.copilot.config'), key: sessionStorage.getItem('mindcanvas.copilot.key')})")
            check("invalid submissions never persist config or API key", unsaved["config"] is None and unsaved["key"] is None, unsaved)

            # Key visibility toggle, then cancel restores saved values.
            page.locator("#cpKeyToggle").click()
            toggle1 = page.evaluate("() => ({type: document.querySelector('#cpApiKey').type, pressed: document.querySelector('#cpKeyToggle').getAttribute('aria-pressed'), text: document.querySelector('#cpKeyToggle').textContent.trim()})")
            page.locator("#cpKeyToggle").click()
            toggle2 = page.evaluate("() => ({type: document.querySelector('#cpApiKey').type, pressed: document.querySelector('#cpKeyToggle').getAttribute('aria-pressed'), text: document.querySelector('#cpKeyToggle').textContent.trim()})")
            check("API Key visibility toggle masks/unmasks only the field", toggle1["type"] == "text" and toggle1["pressed"] == "true" and toggle1["text"] == "隐藏" and toggle2["type"] == "password" and toggle2["pressed"] == "false" and toggle2["text"] == "显示", (toggle1, toggle2))

            page.locator("#cpBaseUrl").fill("https://changed.example.com/v1")
            page.locator("#cpApiKey").fill("sk-cancelled-key")
            page.locator("#cpModel").fill("取消的模型")
            page.locator("#cpSettingsCancel").click(); page.wait_for_timeout(120)
            cancel_state = page.evaluate("() => ({settingsHidden: document.querySelector('#cpSettingsView').hidden, chatHidden: document.querySelector('#cpChatView').hidden, label: document.querySelector('#cpModelLabel').textContent.trim(), config: localStorage.getItem('mindcanvas.copilot.config'), key: sessionStorage.getItem('mindcanvas.copilot.key')})")
            check("cancel discards unsaved settings and returns to chat", cancel_state["settingsHidden"] and not cancel_state["chatHidden"] and cancel_state["label"] == "未配置模型" and cancel_state["config"] is None and cancel_state["key"] is None, cancel_state)
            page.locator("#cpSettingsBtn").click(); page.wait_for_timeout(120)
            restored = page.evaluate("() => ({base: document.querySelector('#cpBaseUrl').value, key: document.querySelector('#cpApiKey').value, model: document.querySelector('#cpModel').value, type: document.querySelector('#cpApiKey').type})")
            check("reopened settings do not retain cancelled edits", restored == {"base": "", "key": "", "model": "", "type": "password"}, restored)

            # Escape closes settings first, then the panel.
            page.keyboard.press("Escape"); page.wait_for_timeout(160)
            esc1 = page.evaluate("() => ({panelHidden: document.querySelector('#copilotPanel').hidden, settingsHidden: document.querySelector('#cpSettingsView').hidden, chatHidden: document.querySelector('#cpChatView').hidden, active: document.activeElement.id})")
            page.keyboard.press("Escape"); page.wait_for_timeout(160)
            esc2 = page.evaluate("() => ({panelHidden: document.querySelector('#copilotPanel').hidden, active: document.activeElement.id})")
            check("Escape first exits settings, then closes the panel", not esc1["panelHidden"] and esc1["settingsHidden"] and not esc1["chatHidden"] and esc2["panelHidden"] and esc2["active"] == "copilotOrb", (esc1, esc2))

            # Sending before configuration opens settings and does not lose input.
            page.locator("#copilotOrb").click(); page.wait_for_timeout(180)
            page.locator("#cpInput").fill("未配置测试")
            page.locator("#cpSend").click(); page.wait_for_timeout(150)
            unconf = page.evaluate("() => ({settingsVis: !document.querySelector('#cpSettingsView').hidden, msg: document.querySelector('#cpSettingsMsg').textContent.trim(), input: document.querySelector('#cpInput').value, config: localStorage.getItem('mindcanvas.copilot.config')})")
            check("sending without configuration explains the requirement in settings", unconf["settingsVis"] and "Base URL" in unconf["msg"] and unconf["input"] == "未配置测试" and unconf["config"] is None, unconf)

            # Save valid config (trailing slash normalized, key session-only).
            page.locator("#cpBaseUrl").fill("https://api.example.com/v1/")
            page.locator("#cpApiKey").fill(SECRET)
            page.locator("#cpModel").fill("demo-model")
            page.locator("#cpKeyToggle").click()  # mask again before screenshot/save
            page.screenshot(path=str(ART / "copilot-settings.png"))
            page.locator("#cpSettingsSave").click(); page.wait_for_timeout(180)
            saved = page.evaluate(
                """() => {
                    const ls = Object.fromEntries(Object.keys(localStorage).map(k => [k, localStorage.getItem(k)]));
                    const panel = document.querySelector('#copilotPanel');
                    return {
                        panelHidden: panel.hidden, chatVis: !document.querySelector('#cpChatView').hidden, settingsHidden: document.querySelector('#cpSettingsView').hidden,
                        pressed: document.querySelector('#cpSettingsBtn').getAttribute('aria-pressed'),
                        label: document.querySelector('#cpModelLabel').textContent.trim(), online: document.querySelector('#cpModelLabel').classList.contains('online'),
                        emptyText: document.querySelector('#cpEmptyText').textContent.trim(),
                        config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}'), ls, session: sessionStorage.getItem('mindcanvas.copilot.key'),
                        input: document.querySelector('#cpInput').value, html: document.documentElement.outerHTML,
                        data: JSON.stringify(MindCanvas.getData()), exportHtml: MindCanvas.exportHTML(), svg: MindCanvas.exportSVG(),
                        md: MindCanvas.toMarkdownFull(), opml: MindCanvas.toOpml()
                    };
                }"""
            )
            check("saving settings returns to chat and updates model status", not saved["panelHidden"] and saved["chatVis"] and saved["settingsHidden"] and saved["pressed"] == "false" and saved["label"] == "demo-model" and saved["online"] and "输入问题" in saved["emptyText"], saved["label"])
            check("Base URL/Model persist in localStorage; key persists only in sessionStorage", saved["config"] == {"baseUrl": "https://api.example.com/v1", "model": "demo-model"} and saved["session"] == SECRET, saved["config"])
            check("API key is absent from localStorage, runtime DOM, data and exports", all(SECRET not in x for x in [json.dumps(saved["ls"], ensure_ascii=False), saved["html"], saved["data"], saved["exportHtml"], saved["svg"], saved["md"], saved["opml"]]), "secret leaked in offline snapshot")
            page.screenshot(path=str(ART / "copilot-desktop-light.png"))

            # Persisted settings reopen with masked key; key remains session-only in storage.
            page.locator("#cpSettingsBtn").click(); page.wait_for_timeout(130)
            persisted = page.evaluate("() => ({base: document.querySelector('#cpBaseUrl').value, model: document.querySelector('#cpModel').value, key: document.querySelector('#cpApiKey').value, type: document.querySelector('#cpApiKey').type})")
            check("reopened settings restore Base URL/Model and masked session key", persisted == {"base": "https://api.example.com/v1", "model": "demo-model", "key": SECRET, "type": "password"}, persisted)
            page.locator("#cpSettingsCancel").click(); page.wait_for_timeout(120)

            # Dark theme integration.
            page.locator("[data-act=theme]").click(); page.wait_for_timeout(350)
            dark = page.evaluate(
                """() => {
                    const root = getComputedStyle(document.documentElement), panel = getComputedStyle(document.querySelector('#copilotPanel'));
                    const pr = document.querySelector('#copilotPanel').getBoundingClientRect(), orb = document.querySelector('#copilotOrb').getBoundingClientRect();
                    return {theme: document.documentElement.dataset.theme, card: root.getPropertyValue('--card').trim(), bg: root.getPropertyValue('--bg').trim(), panelBg: panel.backgroundColor, panelColor: panel.color, text: root.getPropertyValue('--text').trim(), panel: {left:pr.left, top:pr.top, right:pr.right, bottom:pr.bottom}, orb: {width:orb.width, height:orb.height}};
                }"""
            )
            check("dark theme variables apply to the panel without breaking layout", dark["theme"] == "dark" and dark["card"] == "#1c202b" and dark["panelBg"] != "rgba(0, 0, 0, 0)" and dark["panel"]["right"] <= 1400 and dark["panel"]["bottom"] <= 900 and dark["orb"]["width"] == 46, dark)
            page.screenshot(path=str(ART / "copilot-desktop-dark.png"))
            page.locator("[data-act=theme]").click(); page.wait_for_timeout(250)
            check("theme toggle returns to light", page.evaluate("() => document.documentElement.dataset.theme") == "light")

            # Orb/panel stay fixed under layout switch, zoom and pan.
            page.locator("#cpCloseBtn").click(); page.wait_for_timeout(150)
            before = page.evaluate("() => ({orb: (() => { const r = document.querySelector('#copilotOrb').getBoundingClientRect(); return {l:r.left,t:r.top,w:r.width,h:r.height}; })(), view: MindCanvas.getState().view, layout: MindCanvas.getLayout()})")
            page.evaluate("() => MindCanvas.setLayout('org')"); page.wait_for_timeout(550)
            after_layout = page.evaluate("() => ({orb: (() => { const r = document.querySelector('#copilotOrb').getBoundingClientRect(); return {l:r.left,t:r.top,w:r.width,h:r.height}; })(), view: MindCanvas.getState().view, layout: MindCanvas.getLayout()})")
            page.mouse.move(1020, 320); page.mouse.wheel(0, -360); page.wait_for_timeout(400)
            after_zoom = page.evaluate("() => ({orb: (() => { const r = document.querySelector('#copilotOrb').getBoundingClientRect(); return {l:r.left,t:r.top,w:r.width,h:r.height}; })(), view: MindCanvas.getState().view})")
            page.mouse.move(1020, 620); page.mouse.down(); page.mouse.move(1080, 670, steps=5); page.mouse.up(); page.wait_for_timeout(250)
            after_pan = page.evaluate("() => ({orb: (() => { const r = document.querySelector('#copilotOrb').getBoundingClientRect(); return {l:r.left,t:r.top,w:r.width,h:r.height}; })(), view: MindCanvas.getState().view})")
            def same_orb(a, b):
                return all(abs(a["orb"][k] - b["orb"][k]) < 0.6 for k in ("l", "t", "w", "h"))
            check("Orb remains fixed while switching layout", after_layout["layout"] == "org" and same_orb(before, after_layout), (before, after_layout))
            check("Orb remains fixed while zooming and panning the SVG canvas", after_zoom["view"]["k"] != before["view"]["k"] and (after_pan["view"]["x"] != after_zoom["view"]["x"] or after_pan["view"]["y"] != after_zoom["view"]["y"]) and same_orb(before, after_zoom) and same_orb(before, after_pan), (before, after_zoom, after_pan))
            page.locator("#copilotOrb").click()
            page.wait_for_function("() => { const p = document.querySelector('#copilotPanel'); return p && !p.hidden && p.getAnimations().every(a => a.playState !== 'running'); }", timeout=3000)
            page.wait_for_timeout(40)
            panel_after = rect(page, "#copilotPanel")
            check("panel reopens at the same fixed position after canvas transforms", abs(panel_after["left"] - panel_r["left"]) < 0.6 and abs(panel_after["top"] - panel_r["top"]) < 0.6, (panel_r, panel_after))
            ctx.close()

            # Reduced motion: nonessential Orb breathing/flow/glow animations stop.
            rmctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True, reduced_motion="reduce")
            rmpage = rmctx.new_page()
            attach(rmpage, "reduced-motion")
            rmpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            rmpage.wait_for_timeout(450)
            reduced = rmpage.evaluate(
                """() => {
                    const o = document.querySelector('#copilotOrb');
                    const cs = s => getComputedStyle(o.querySelector(s));
                    const core = cs('.cp-orb-core');
                    return {anims: o.getAnimations({subtree: true}).length, coreAnim: core.animationName, haloAnim: cs('.cp-orb-halo').animationName, ringAnim: cs('.cp-orb-ring').animationName, waveAnims: ['a','b','c'].map(k => cs('.cp-orb-wave-' + k).animationName), cloudAnim: cs('.cp-orb-cloud').animationName, sheenAnim: cs('.cp-orb-sheen').animationName, refractAnim: cs('.cp-orb-refract').animationName, coreTransform: core.transform, layers: !!o.querySelector('.cp-orb-wave-a') && !!o.querySelector('.cp-orb-cloud') && !!o.querySelector('.cp-orb-sheen'), bg: core.backgroundImage};
                }"""
            )
            check("prefers-reduced-motion stops all nonessential Orb animations while keeping its static liquid layers", reduced["anims"] == 0 and reduced["coreAnim"] == "none" and reduced["haloAnim"] == "none" and reduced["ringAnim"] == "none" and reduced["cloudAnim"] == "none" and reduced["sheenAnim"] == "none" and reduced["refractAnim"] == "none" and all(a == "none" for a in reduced["waveAnims"]) and reduced["coreTransform"] == "none" and reduced["layers"] and "radial-gradient" in reduced["bg"] and "linear-gradient" in reduced["bg"], reduced)
            rmpage.locator("#copilotOrb").click(); rmpage.wait_for_timeout(160)
            rm_deck = rmpage.evaluate(
                """() => {
                    const cards = [...document.querySelectorAll('#cpAiDeck .cp-ai-card')];
                    const cs = (el, sel) => getComputedStyle(el.querySelector(sel));
                    const snap = c => ({
                        anim: getComputedStyle(c).animationName, trans: getComputedStyle(c).transitionDuration, op: +getComputedStyle(c).opacity,
                        tiltAnim: cs(c, '.cp-ai-tilt').animationName, tiltTrans: cs(c, '.cp-ai-tilt').transitionDuration,
                        innerAnim: cs(c, '.cp-ai-card-inner').animationName, innerTrans: cs(c, '.cp-ai-card-inner').transitionDuration,
                        innerTransform: cs(c, '.cp-ai-card-inner').transform, box: (() => { const r = c.getBoundingClientRect(); return {w: r.width, h: r.height, top: r.top, bottom: r.bottom}; })()
                    });
                    const before = cards.map(snap);
                    const first = cards[0];
                    first.click();
                    const after = snap(first);
                    return {
                        count: cards.length, before, after,
                        flipped: first.classList.contains('is-flipped'), pressed: first.getAttribute('aria-pressed'),
                        deckAnims: document.querySelector('#cpAiDeck').getAnimations({subtree: true}).map(a => a.playState),
                        panelHidden: document.querySelector('#copilotPanel').hidden, emptyVis: !document.querySelector('#cpEmpty').hidden && !!document.querySelector('#cpEmpty').offsetHeight,
                        config: localStorage.getItem('mindcanvas.copilot.config'),
                        inView: cards.every(c => { const r = c.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth && r.top >= 0 && r.bottom <= innerHeight; })
                    };
                }"""
            )
            check(
                "prefers-reduced-motion disables all card animations and interaction transitions while keeping all six cards visible",
                rm_deck["count"] == 6 and rm_deck["panelHidden"] is False and rm_deck["emptyVis"] and rm_deck["inView"]
                and all(s["anim"] == "none" and s["trans"] == "0s" and s["tiltAnim"] == "none" and s["tiltTrans"] == "0s" and s["innerAnim"] == "none" and s["innerTrans"] == "0s" and s["op"] >= 0.9 and s["box"]["w"] >= 70 and s["box"]["h"] >= 100 for s in rm_deck["before"])
                and rm_deck["deckAnims"] == [] and rm_deck["flipped"] and rm_deck["pressed"] == "true" and "matrix3d(-1" in rm_deck["after"]["innerTransform"] and rm_deck["config"] is None,
                {"before": rm_deck["before"][:2], "deckAnims": rm_deck["deckAnims"], "flipped": rm_deck["flipped"], "after": rm_deck["after"]},
            )
            rmpage.screenshot(path=str(ART / "copilot-cards-reduced.png"))
            rmpage.locator('.cp-ai-card[data-agent="gemini"]').click(); rmpage.wait_for_timeout(120)
            rmpage.screenshot(path=str(ART / "copilot-cards-reduced.png"))
            rmctx.close()

            # ------------------------------------------------------------------
            # 1b. DeepSeek config normalization and legacy migration
            # ------------------------------------------------------------------
            print("\n== DeepSeek config normalization and legacy migration ==")
            nctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=True)
            npage = nctx.new_page()
            attach(npage, "normalize")
            npage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            npage.wait_for_timeout(700)
            npage.evaluate(
                """(secret) => {
                    localStorage.setItem('mindcanvas.copilot.config', JSON.stringify({baseUrl: 'https://www.deepseek.com', model: 'deepseek-v4.1-flash'}));
                    sessionStorage.setItem('mindcanvas.copilot.key', secret);
                }""",
                SECRET,
            )
            npage.reload(wait_until="load")
            npage.wait_for_timeout(750)
            migrated = npage.evaluate(
                """() => ({
                    config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}'),
                    sessionKey: sessionStorage.getItem('mindcanvas.copilot.key'),
                    ls: JSON.stringify(localStorage), html: document.documentElement.outerHTML,
                    data: JSON.stringify(MindCanvas.getData()),
                    label: document.querySelector('#cpModelLabel').textContent.trim(),
                    online: document.querySelector('#cpModelLabel').classList.contains('online')
                })"""
            )
            check("legacy DeepSeek website URL and alias model migrate on reload", migrated["config"] == {"baseUrl": "https://api.deepseek.com", "model": "deepseek-flash"} and migrated["label"] == "deepseek-flash" and migrated["online"] and migrated["sessionKey"] == SECRET, migrated["config"])
            check("migrated config keeps API key session-only and out of DOM/data/localStorage", SECRET not in migrated["ls"] and SECRET not in migrated["html"] and SECRET not in migrated["data"], "secret leaked during migration")
            open_panel(npage)
            npage.locator("#cpSettingsBtn").click(); npage.wait_for_timeout(140)
            migrated_form = npage.evaluate("() => ({base: document.querySelector('#cpBaseUrl').value, model: document.querySelector('#cpModel').value, key: document.querySelector('#cpApiKey').value, type: document.querySelector('#cpApiKey').type})")
            check("migrated normalized values are shown in settings with masked session key", migrated_form == {"base": "https://api.deepseek.com", "model": "deepseek-flash", "key": SECRET, "type": "password"}, {k: v for k, v in migrated_form.items() if k != "key"})

            # Saving via UI normalizes website URL/subpath + alias model and reports the correction.
            npage.locator("#cpBaseUrl").fill("https://www.deepseek.com/v1/")
            npage.locator("#cpModel").fill("deepseek-v4.1-flash")
            npage.locator("#cpSettingsSave").click(); npage.wait_for_timeout(180)
            normalized = npage.evaluate(
                """() => ({
                    config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}'),
                    toast: document.querySelector('#toast').textContent.trim(), toastCls: document.querySelector('#toast').className,
                    label: document.querySelector('#cpModelLabel').textContent.trim(), online: document.querySelector('#cpModelLabel').classList.contains('online'),
                    sessionKey: sessionStorage.getItem('mindcanvas.copilot.key'), ls: JSON.stringify(localStorage),
                    hidden: document.querySelector('#cpSettingsView').hidden
                })"""
            )
            check("saving DeepSeek website Base URL with /v1/ normalizes hostpath and maps alias model", normalized["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "deepseek-flash"} and normalized["hidden"] and normalized["label"] == "deepseek-flash" and normalized["online"], normalized["config"])
            check("normalization toast explains the corrections and key stays session-only", "已保存并规范设置" in normalized["toast"] and "api.deepseek.com" in normalized["toast"] and "deepseek-flash" in normalized["toast"] and normalized["sessionKey"] == SECRET and SECRET not in normalized["ls"], normalized["toast"])

            # HTTP API host is upgraded to HTTPS; full endpoint URLs are accepted without duplication.
            npage.locator("#cpSettingsBtn").click(); npage.wait_for_timeout(130)
            npage.locator("#cpBaseUrl").fill("http://api.deepseek.com/")
            npage.locator("#cpModel").fill("deepseek-v4-pro")
            npage.locator("#cpSettingsSave").click(); npage.wait_for_timeout(180)
            https_cfg = npage.evaluate("() => ({config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}'), toast: document.querySelector('#toast').textContent.trim()})")
            check("HTTP DeepSeek API host is upgraded to HTTPS with an explicit notice", https_cfg["config"] == {"baseUrl": "https://api.deepseek.com", "model": "deepseek-v4-pro"} and "HTTPS" in https_cfg["toast"], https_cfg)
            npage.locator("#cpSettingsBtn").click(); npage.wait_for_timeout(130)
            npage.locator("#cpBaseUrl").fill("https://api.example.com/v1/chat/completions/")
            npage.locator("#cpModel").fill("endpoint-model")
            npage.locator("#cpSettingsSave").click(); npage.wait_for_timeout(180)
            endpoint_cfg = npage.evaluate("() => ({config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}'), label: document.querySelector('#cpModelLabel').textContent.trim()})")
            check("full /chat/completions Base URL is accepted and trailing slash trimmed", endpoint_cfg["config"] == {"baseUrl": "https://api.example.com/v1/chat/completions", "model": "endpoint-model"} and endpoint_cfg["label"] == "endpoint-model", endpoint_cfg)
            nctx.close()

            # ------------------------------------------------------------------
            # 1c. Header + AI brand cards: no header avatar, six-card fan,
            #     preview-only flip, provider highlight sync, selector, avatars
            # ------------------------------------------------------------------
            print("\n== header & AI brand cards: six-card fan, preview-only flip, provider sync ==")
            pvctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=False)
            pvpage = pvctx.new_page()
            attach(pvpage, "provider-avatar")

            def pv_state(pg) -> dict:
                return pg.evaluate(
                    """() => {
                        const q = s => document.querySelector(s);
                        const boxOf = el => { const b = el.getBoundingClientRect(); return {left: b.left, top: b.top, right: b.right, bottom: b.bottom, width: b.width, height: b.height}; };
                        const one = el => {
                            if (!el) return null;
                            const svg = el.querySelector('svg'), r = el.getBoundingClientRect(), sr = svg ? svg.getBoundingClientRect() : null, c = getComputedStyle(el);
                            return {provider: el.dataset.provider || '', tone: el.dataset.tone || '', logo: el.dataset.logo || '', cpA: c.getPropertyValue('--cp-a').trim(),
                                svg: !!svg, vb: svg ? svg.getAttribute('viewBox') : '', html: el.innerHTML, img: !!el.querySelector('img'),
                                w: r.width, h: r.height, radius: c.borderRadius, bg: c.backgroundImage, color: c.color, svgW: sr ? sr.width : 0, svgH: sr ? sr.height : 0};
                        };
                        const angleOf = el => {
                            const t = getComputedStyle(el).transform;
                            if (!t || t === 'none') return 0;
                            const m = t.match(/matrix\\(([^)]+)\\)/);
                            if (!m) return 0;
                            const p = m[1].split(',').map(Number);
                            return Math.round(Math.atan2(p[1], p[0]) * 180 / Math.PI * 10) / 10;
                        };
                        const header = q('.cp-head'), brand = q('.cp-brand'), deck = q('#cpAiDeck'), empty = q('#cpEmpty');
                        const cards = [...document.querySelectorAll('#cpAiDeck .cp-ai-card')].map(card => {
                            const front = card.querySelector('.cp-ai-front'), back = card.querySelector('.cp-ai-back');
                            const logo = card.querySelector('.cp-ai-logo svg'), backLogo = card.querySelector('.cp-ai-back-logo svg');
                            const inner = card.querySelector('.cp-ai-card-inner'), tilt = card.querySelector('.cp-ai-tilt');
                            const cs = getComputedStyle(card), fc = front ? getComputedStyle(front) : null;
                            const ic = inner ? getComputedStyle(inner) : null, tc = tilt ? getComputedStyle(tilt) : null;
                            const badge = card.querySelector('.cp-ai-current'), chip = card.querySelector('.cp-ai-chip');
                            return {
                                agent: card.dataset.agent || '', provider: card.dataset.provider || '', tag: card.tagName, type: card.getAttribute('type') || '',
                                current: card.classList.contains('is-current'), currentAttr: card.getAttribute('aria-current') || '', currentData: card.dataset.current || '',
                                flipped: card.classList.contains('is-flipped'), pressed: card.getAttribute('aria-pressed') || '',
                                name: (card.querySelector('.cp-ai-name')?.textContent || '').trim(), by: (card.querySelector('.cp-ai-by')?.textContent || '').trim(),
                                chip: (chip?.textContent || '').trim(), backName: (card.querySelector('.cp-ai-back-name')?.textContent || '').trim(),
                                backDesc: (card.querySelector('.cp-ai-back-desc')?.textContent || '').trim(), backNote: (card.querySelector('.cp-ai-back-note')?.textContent || '').trim(),
                                badgeText: (badge?.textContent || '').trim(), badgeDisplay: badge ? getComputedStyle(badge).display : '', chipDisplay: chip ? getComputedStyle(chip).display : '',
                                logoSvg: !!logo, backLogoSvg: !!backLogo, logoPathCount: logo ? logo.querySelectorAll('path,circle,rect,ellipse,g,line,polygon').length : 0,
                                vb: logo ? (logo.getAttribute('viewBox') || '') : '',
                                svgHtml: logo ? logo.outerHTML : '', backSvgHtml: backLogo ? backLogo.outerHTML : '',
                                hasImage: !!card.querySelector('img,image,use[href]'), external: /(href|url)\\s*[=(]\\s*["']?https?:/i.test(card.innerHTML),
                                logoTone: (card.querySelector('.cp-ai-logo')?.dataset.tone) || '', backLogoTone: (card.querySelector('.cp-ai-back-logo')?.dataset.tone) || '',
                                logoBg: card.querySelector('.cp-ai-logo') ? getComputedStyle(card.querySelector('.cp-ai-logo')).backgroundImage : '',
                                logoBorder: card.querySelector('.cp-ai-logo') ? getComputedStyle(card.querySelector('.cp-ai-logo')).borderTopColor : '',
                                logoColor: card.querySelector('.cp-ai-logo') ? getComputedStyle(card.querySelector('.cp-ai-logo')).color : '',
                                box: boxOf(card), angle: angleOf(card), z: cs.zIndex, opacity: +cs.opacity, transform: cs.transform,
                                animationName: cs.animationName, animationDur: cs.animationDuration, transitionDur: cs.transitionDuration,
                                tiltAnimation: tc ? tc.animationName : '', tiltPlay: tc ? tc.animationPlayState : '',
                                runningAnims: card.getAnimations({subtree: true}).filter(a => a.playState === 'running').length,
                                innerTransform: ic ? ic.transform : '', innerTransition: ic ? ic.transitionDuration : '',
                                radius: cs.borderRadius, bg: fc ? fc.backgroundImage : '', borderColor: fc ? fc.borderColor : '', shadow: fc ? fc.boxShadow : '',
                                ariaLabel: card.getAttribute('aria-label') || '', title: card.getAttribute('title') || ''
                            };
                        });
                        const msgs = [...document.querySelectorAll('#cpMessages .cp-msg')];
                        const sel = q('#cpProviderSelect'), hint = q('#cpProviderHint'), orb = q('#copilotOrb');
                        const brandEl = q('#cpTitle'), modelEl = q('#cpModelLabel'), settingsBtn = q('#cpSettingsBtn'), closeBtn = q('#cpCloseBtn');
                        return {
                            header: {
                                hasOrb: !!q('#cpBrandOrb,.cp-brand-orb'), brandMedia: brand ? brand.querySelectorAll('svg,img,.cp-msg-avatar,.cp-brand-orb').length : -1,
                                brandText: brand ? brand.innerText.replace(/\\s+/g, ' ').trim() : '', title: brandEl ? brandEl.textContent.trim() : '', model: modelEl ? modelEl.textContent.trim() : '',
                                gap: brand ? getComputedStyle(brand).columnGap : '', padLeft: header ? getComputedStyle(header).paddingLeft : '',
                                settingsSvg: !!(settingsBtn && settingsBtn.querySelector('svg')), closeSvg: !!(closeBtn && closeBtn.querySelector('svg')),
                                settingsVis: !!(settingsBtn && settingsBtn.offsetWidth), closeVis: !!(closeBtn && closeBtn.offsetWidth), box: header ? boxOf(header) : null
                            },
                            empty: {
                                oldOrb: document.querySelectorAll('#cpEmptyOrb,.cp-empty-orb').length, oldHeaderOrb: document.querySelectorAll('#cpBrandOrb,.cp-brand-orb').length,
                                spark: document.querySelectorAll('#copilotPanel [data-icon="spark"]').length, deck: !!deck,
                                deckRole: deck ? deck.getAttribute('role') || '' : '', deckLabel: deck ? deck.getAttribute('aria-label') || '' : '', deckBox: deck ? boxOf(deck) : null,
                                emptyBox: empty ? boxOf(empty) : null, hint: q('#cpAiHint') ? q('#cpAiHint').textContent.trim() : '', status: q('#cpAiStatus') ? q('#cpAiStatus').textContent.trim() : '',
                                hintRole: q('#cpAiHint') ? q('#cpAiHint').getAttribute('role') || '' : '', hintLive: q('#cpAiHint') ? q('#cpAiHint').getAttribute('aria-live') || '' : '',
                                text: q('#cpEmptyText') ? q('#cpEmptyText').textContent.trim() : '', settingsBtnVis: !!(q('#cpEmptySettings') && q('#cpEmptySettings').offsetWidth)
                            },
                            cards, deckAnims: deck ? deck.getAnimations({subtree: true}).filter(a => a.playState === 'running').length : 0,
                            focusCard: q('.cp-ai-card:focus-visible') ? q('.cp-ai-card:focus-visible').dataset.agent : '',
                            orbIcons: orb.querySelectorAll('svg,[data-icon]').length, sparkPlaceholders: document.querySelectorAll('#copilotPanel [data-icon="spark"]').length,
                            hoveredAgent: q('.cp-ai-card:hover') ? q('.cp-ai-card:hover').dataset.agent : '',
                            custom: {
                                visible: !!(q('#cpCustomFields') && !q('#cpCustomFields').hidden && q('#cpCustomFields').offsetHeight),
                                name: q('#cpCustomName') ? q('#cpCustomName').value : '', nameDisabled: !!(q('#cpCustomName') && q('#cpCustomName').disabled),
                                logoName: q('#cpCustomLogoName') ? q('#cpCustomLogoName').textContent.trim() : '', logoKind: (q('#cpCustomLogoName')?.dataset.logo) || '',
                                clearVis: !!(q('#cpCustomLogoClear') && !q('#cpCustomLogoClear').hidden), pickDisabled: !!(q('#cpCustomLogoPick') && q('#cpCustomLogoPick').disabled),
                                hint: q('#cpCustomHint') ? q('#cpCustomHint').textContent.trim() : '', msg: q('#cpSettingsMsg') ? q('#cpSettingsMsg').textContent.trim() : ''
                            },
                            settingsScrollW: q('#cpSettingsView') ? q('#cpSettingsView').scrollWidth : 0, settingsClientW: q('#cpSettingsView') ? q('#cpSettingsView').clientWidth : 0,
                            preview: one(q('#cpProviderPreview')),
                            assistant: msgs.filter(r => r.classList.contains('assistant')).map(r => one(r.querySelector('.cp-msg-avatar'))),
                            user: msgs.filter(r => r.classList.contains('user')).map(r => { const a = r.querySelector('.cp-msg-avatar'); return {text: (a?.textContent || '').trim(), svg: !!a?.querySelector('svg')}; }),
                            options: sel ? [...sel.options].map(o => o.value) : [], sel: sel ? sel.value : '', hint: hint ? hint.textContent.trim() : '',
                            config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}'),
                            ls: localStorage.getItem('mindcanvas.copilot.config'), ss: sessionStorage.getItem('mindcanvas.copilot.key'),
                            msgCount: msgs.length, theme: document.documentElement.dataset.theme,
                            settingsHidden: q('#cpSettingsView').hidden, chatHidden: q('#cpChatView').hidden,
                            scrollW: document.documentElement.scrollWidth, innerW: innerWidth
                        };
                    }"""
                )

            def pv_save(base: str, model: str, provider: str = "auto") -> None:
                if pvpage.locator("#cpSettingsView").is_hidden():
                    pvpage.locator("#cpSettingsBtn").click()
                    pvpage.wait_for_timeout(110)
                pvpage.locator("#cpBaseUrl").fill(base)
                pvpage.locator("#cpApiKey").fill(SECRET)
                pvpage.locator("#cpModel").fill(model)
                pvpage.locator("#cpProviderSelect").select_option(provider)
                pvpage.wait_for_timeout(60)
                pvpage.locator("#cpSettingsSave").click()
                pvpage.wait_for_timeout(190)

            pvpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            pvpage.wait_for_timeout(750)
            open_panel(pvpage)
            pvpage.wait_for_timeout(860)  # let the six-card deal animation settle
            pv0 = pv_state(pvpage)
            gradient = ("rgb(37, 99, 235)", "rgb(8, 145, 178)", "rgb(34, 211, 238)")
            agent_ids = ["openai", "claude", "gemini", "deepseek", "kimi", "qwen"]
            provider_ids = ["openai", "anthropic", "gemini", "deepseek", "moonshot", "qwen"]
            brand_names = ["ChatGPT", "Claude", "Gemini", "DeepSeek", "Kimi", "通义千问"]

            check(
                "header removes the left avatar placeholder and keeps title, model status, settings and close compact",
                not pv0["header"]["hasOrb"] and pv0["header"]["brandMedia"] == 0 and pv0["header"]["title"] == "Knowledge Copilot"
                and "未配置模型" in pv0["header"]["brandText"] and pv0["header"]["settingsSvg"] and pv0["header"]["closeSvg"]
                and pv0["header"]["settingsVis"] and pv0["header"]["closeVis"] and pv0["header"]["gap"] in ("normal", "0px")
                and pv0["header"]["padLeft"] == "12px" and pv0["header"]["box"]["height"] <= 56,
                pv0["header"],
            )

            cards0 = pv0["cards"]
            check(
                "empty state replaces the star/orb with six distinct local-SVG AI brand cards (GPT, Claude, Gemini, DeepSeek, Kimi, Qwen)",
                [c["agent"] for c in cards0] == agent_ids and [c["provider"] for c in cards0] == provider_ids and [c["name"] for c in cards0] == brand_names
                and pv0["empty"]["deck"] and pv0["empty"]["oldOrb"] == 0 and pv0["empty"]["oldHeaderOrb"] == 0 and pv0["empty"]["spark"] == 0 and pv0["sparkPlaceholders"] == 0
                and len({c["svgHtml"] for c in cards0}) == 6
                and all(c["tag"] == "BUTTON" and c["type"] == "button" and c["logoSvg"] and c["backLogoSvg"] and c["logoPathCount"] >= 1
                        and c["by"] and c["chip"] and c["backName"] == c["name"] and c["backDesc"] and "不改配置" in c["backNote"]
                        and not c["hasImage"] and not c["external"] and "不会更改 API 配置" in c["ariaLabel"] and c["title"]
                        and c["bg"].count("gradient") >= 3
                        for c in cards0),
                [(c["agent"], c["name"], c["by"], c["chip"], c["logoPathCount"], c["external"]) for c in cards0],
            )

            check(
                "empty-state deck is labelled, explains it is preview-only, and highlights no card while unconfigured",
                pv0["empty"]["deckRole"] == "group" and "AI" in pv0["empty"]["deckLabel"] and pv0["empty"]["hintRole"] == "status"
                and pv0["empty"]["hintLive"] == "polite" and pv0["empty"]["status"] == "尚未配置 API"
                and "不会更改 API 配置" in pv0["empty"]["hint"] and "翻面" in pv0["empty"]["hint"] and pv0["empty"]["hint"].count("不会更改 API 配置") == 1
                and pv0["empty"]["settingsBtnVis"] and "输入问题" not in pv0["empty"]["text"]
                and not any(c["current"] for c in cards0) and all(c["currentData"] == "false" and not c["currentAttr"] and c["badgeDisplay"] == "none" for c in cards0)
                and pv0["orbIcons"] == 0 and pv0["config"] == {} and pv0["ls"] is None and pv0["ss"] is None,
                (pv0["empty"], [c["current"] for c in cards0], pv0["config"]),
            )

            check(
                "six cards fan out, overlap and tilt inside the empty state with rounded gradients, depth shadows and local-only SVGs",
                all(c["radius"] == "13px" for c in cards0)
                and all(c["box"]["left"] >= pv0["empty"]["emptyBox"]["left"] - 1 and c["box"]["right"] <= pv0["empty"]["emptyBox"]["right"] + 1 for c in cards0)
                and all(c["box"]["top"] >= pv0["empty"]["deckBox"]["top"] - 1 and c["box"]["bottom"] <= pv0["empty"]["deckBox"]["bottom"] + 1 for c in cards0)
                and all(cards0[i + 1]["box"]["left"] < cards0[i]["box"]["right"] - 10 for i in range(5))
                and abs(cards0[0]["angle"]) >= 10 and abs(cards0[5]["angle"]) >= 10 and cards0[0]["angle"] < 0 < cards0[5]["angle"]
                and cards0[0]["angle"] < cards0[1]["angle"] < cards0[2]["angle"] and cards0[3]["angle"] < cards0[4]["angle"] < cards0[5]["angle"]
                and max(c["box"]["top"] for c in cards0) - min(c["box"]["top"] for c in cards0) >= 2
                and all("radial-gradient" in c["bg"] and "linear-gradient" in c["bg"] for c in cards0)
                and all("rgba(" in c["shadow"] and "inset" in c["shadow"] for c in cards0)
                and all("http" not in c["svgHtml"].lower() and "http" not in c["backSvgHtml"].lower() and "<image" not in c["svgHtml"].lower() for c in cards0)
                and pv0["empty"]["deckBox"]["right"] <= pv0["empty"]["emptyBox"]["right"] and pv0["empty"]["deckBox"]["left"] >= pv0["empty"]["emptyBox"]["left"],
                {"angles": [c["angle"] for c in cards0], "boxes": [(round(c["box"]["left"]), round(c["box"]["right"])) for c in cards0], "deck": pv0["empty"]["deckBox"], "empty": pv0["empty"]["emptyBox"]},
            )

            # Resting state: fixed fan with zero automatic / looping motion over time.
            pvpage.wait_for_timeout(650)
            pv_rest = pv_state(pvpage)
            rest_cards = pv_rest["cards"]
            check(
                "all six cards are completely static at rest: fixed fan, no deal/shuffle/loop animations or running transitions",
                all(c["animationName"] == "none" and c["animationDur"] == "0s" and c["tiltAnimation"] == "none"
                    and c["runningAnims"] == 0 and c["opacity"] >= 0.9 and c["box"]["width"] >= 70 and c["box"]["height"] >= 100
                    and c["innerTransform"] == "none" and "0.55s" in c["innerTransition"] for c in rest_cards)
                and pv_rest["deckAnims"] == 0
                and all(rest_cards[i]["transform"] == cards0[i]["transform"] and rest_cards[i]["angle"] == cards0[i]["angle"]
                        and rest_cards[i]["box"] == cards0[i]["box"] for i in range(6)),
                {"animations": [(c["animationName"], c["tiltAnimation"], c["animationDur"], c["runningAnims"], c["opacity"]) for c in rest_cards], "deckAnims": pv_rest["deckAnims"]},
            )

            # Preview-only flip: no API config, storage, settings, message or current highlight side effects.
            flip_btn = pvpage.locator('.cp-ai-card[data-agent="claude"]')
            flip_btn.click(); pvpage.wait_for_timeout(680)
            pv_flip = pv_state(pvpage)
            flip_card = next(c for c in pv_flip["cards"] if c["agent"] == "claude")
            check(
                "clicking a brand card only flips it for preview: no API config, storage, settings, messages or highlight change",
                flip_card["flipped"] and flip_card["pressed"] == "true" and "matrix3d(-1" in flip_card["innerTransform"]
                and [c["agent"] for c in pv_flip["cards"] if c["flipped"]] == ["claude"]
                and pv_flip["config"] == {} and pv_flip["ls"] is None and pv_flip["ss"] is None and pv_flip["msgCount"] == 0
                and pv_flip["settingsHidden"] and not pv_flip["chatHidden"] and pv_flip["empty"]["status"] == "尚未配置 API"
                and "不会更改 API 配置" in pv_flip["empty"]["hint"] and not any(c["current"] for c in pv_flip["cards"]),
                (flip_card, pv_flip["config"], pv_flip["ls"], pv_flip["settingsHidden"], pv_flip["empty"]["status"]),
            )
            pvpage.screenshot(path=str(ART / "copilot-cards-flipped.png"))
            flip_btn.click(); pvpage.wait_for_timeout(680)
            pv_unflip = pv_state(pvpage)
            unflipped_card = next(c for c in pv_unflip["cards"] if c["agent"] == "claude")
            check(
                "clicking the same card again returns it to the front without side effects",
                not unflipped_card["flipped"] and unflipped_card["pressed"] == "false" and unflipped_card["innerTransform"] == "none"
                and not any(c["flipped"] for c in pv_unflip["cards"]) and pv_unflip["config"] == {} and pv_unflip["settingsHidden"] and not pv_unflip["chatHidden"],
                (unflipped_card["flipped"], unflipped_card["pressed"], unflipped_card["innerTransform"], pv_unflip["config"]),
            )

            # Keyboard access: buttons toggle with Space/Enter like a click and never touch config.
            pvpage.locator('.cp-ai-card[data-agent="qwen"]').focus()
            pvpage.keyboard.press("Space"); pvpage.wait_for_timeout(680)
            pv_kb = pv_state(pvpage)
            kb_card = next(c for c in pv_kb["cards"] if c["agent"] == "qwen")
            kb_on = kb_card["flipped"] and kb_card["pressed"] == "true" and [c["agent"] for c in pv_kb["cards"] if c["flipped"]] == ["qwen"] and pv_kb["config"] == {}
            pvpage.keyboard.press("Space"); pvpage.wait_for_timeout(680)
            pv_kb2 = pv_state(pvpage)
            kb_card2 = next(c for c in pv_kb2["cards"] if c["agent"] == "qwen")
            check(
                "cards are keyboard-operable buttons: Space flips and unflips without changing API config",
                kb_on and not kb_card2["flipped"] and kb_card2["pressed"] == "false" and pv_kb2["config"] == {} and pv_kb2["settingsHidden"],
                (kb_on, kb_card2["flipped"], kb_card2["pressed"], pv_kb2["config"]),
            )

            # Keyboard focus: focused card lifts/tilts only while focus-visible; leaving restores the fixed fan.
            kb_focus_on = (pv_kb["focusCard"] == "qwen" and kb_card["transform"] != rest_cards[5]["transform"]
                           and kb_card["z"] in ("40", "46") and kb_card["runningAnims"] == 0 and kb_card["opacity"] == 1)
            pvpage.keyboard.press("Tab"); pvpage.wait_for_timeout(520)
            pv_focus_out = pv_state(pvpage)
            qwen_after = next(c for c in pv_focus_out["cards"] if c["agent"] == "qwen")
            check(
                "keyboard focus triggers a smooth lift/tilt on the focused card, and tabbing away restores its exact rest position",
                kb_focus_on and pv_focus_out["focusCard"] == "" and qwen_after["transform"] == rest_cards[5]["transform"]
                and qwen_after["box"] == rest_cards[5]["box"] and pv_focus_out["deckAnims"] == 0 and pv_focus_out["config"] == {},
                (pv_kb["focusCard"], kb_card["z"], kb_card["transform"], rest_cards[5]["transform"], pv_focus_out["focusCard"], qwen_after["transform"]),
            )

            # Hover: lift + slight tilt only during pointer interaction; leaving restores exact rest transforms.
            pvpage.evaluate("() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }")
            pvpage.mouse.move(900, 300); pvpage.wait_for_timeout(420)
            first_box = rest_cards[0]["box"]
            pvpage.mouse.move(first_box["left"] + 16, first_box["top"] + first_box["height"] / 2)
            pvpage.wait_for_timeout(150)
            pv_mid = pv_state(pvpage)
            pvpage.wait_for_timeout(380)
            pv_hover = pv_state(pvpage)
            hc = pv_hover["cards"][0]
            mid_hc = pv_mid["cards"][0]
            check(
                "hovering a card triggers a smooth lift and slight tilt, then settles with no looping animation",
                pv_hover["hoveredAgent"] == "openai" and hc["z"] == "40" and hc["opacity"] == 1 and hc["transform"] != rest_cards[0]["transform"]
                and abs(hc["angle"]) < abs(rest_cards[0]["angle"]) and hc["runningAnims"] == 0 and pv_hover["deckAnims"] == 0
                and mid_hc["transform"] != rest_cards[0]["transform"] and "0.34s" in hc["transitionDur"] and pv_hover["config"] == {},
                (pv_hover["hoveredAgent"], hc["z"], hc["opacity"], hc["angle"], hc["runningAnims"], mid_hc["transform"], rest_cards[0]["transform"]),
            )
            pvpage.screenshot(path=str(ART / "copilot-cards-hover.png"))
            pvpage.mouse.move(900, 300); pvpage.wait_for_timeout(150)
            pv_leaving = pv_state(pvpage)
            pvpage.wait_for_timeout(420)
            pv_back = pv_state(pvpage)
            check(
                "leaving a hovered card smoothly restores it to its exact fixed fan position with no residual animations",
                pv_leaving["cards"][0]["transform"] != rest_cards[0]["transform"]
                and all(pv_back["cards"][i]["transform"] == rest_cards[i]["transform"] and pv_back["cards"][i]["box"] == rest_cards[i]["box"] for i in range(6))
                and pv_back["deckAnims"] == 0 and pv_back["hoveredAgent"] == "" and pv_back["config"] == {},
                ([c["transform"] == rest_cards[i]["transform"] for i, c in enumerate(pv_back["cards"])], pv_leaving["cards"][0]["transform"], rest_cards[0]["transform"]),
            )

            # Settings provider selector (existing feature) still works and stays separate from read-only cards.
            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(140)
            pv0s = pv_state(pvpage)
            check(
                "provider selector in settings defaults to auto, offers recognized brands plus generic, and previews the generic AI icon",
                pv0s["sel"] == "auto" and len(pv0s["options"]) >= 10 and all(k in pv0s["options"] for k in ("auto", "openai", "deepseek", "anthropic", "gemini", "generic"))
                and pv0s["preview"]["provider"] == "generic" and pv0s["preview"]["svg"] and pv0s["preview"]["w"] == pv0s["preview"]["h"] == 30
                and pv0s["preview"]["svgW"] == pv0s["preview"]["svgH"] == 15 and pv0s["preview"]["radius"] == "50%"
                and all(c in pv0s["preview"]["bg"] for c in gradient) and pv0s["preview"]["color"] == "rgb(255, 255, 255)"
                and all(pv0s["preview"]["html"] != c["svgHtml"] for c in pv0s["cards"]) and "Base URL" in pv0s["hint"]
                and not any(c["current"] for c in pv0s["cards"]),
                (pv0s["sel"], pv0s["options"], pv0s["hint"], pv0s["preview"]),
            )

            pv_save("https://api.deepseek.com/v1", "deepseek-flash")
            pvpage.wait_for_timeout(180)
            pv_ds = pv_state(pvpage)
            ds_card = pv_ds["cards"][3]
            check(
                "saving a DeepSeek Base URL highlights only the DeepSeek card and labels it as the current configuration",
                pv_ds["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "deepseek-flash"}
                and [c["agent"] for c in pv_ds["cards"] if c["current"]] == ["deepseek"] and ds_card["currentAttr"] == "true" and ds_card["currentData"] == "true"
                and ds_card["badgeDisplay"] == "flex" and "当前配置" in ds_card["badgeText"] and ds_card["chipDisplay"] == "none"
                and all(not c["current"] and c["currentAttr"] == "" and c["badgeDisplay"] == "none" for i, c in enumerate(pv_ds["cards"]) if i != 3)
                and pv_ds["empty"]["status"] == "当前配置：DeepSeek" and "不会更改 API 配置" in pv_ds["empty"]["hint"]
                and ds_card["shadow"] != pv_ds["cards"][0]["shadow"] and ds_card["z"] == "25"
                and all(c["logoSvg"] and c["backLogoSvg"] for c in pv_ds["cards"]) and pv_ds["empty"]["status"] != pv0["empty"]["status"],
                (pv_ds["config"], [c["agent"] for c in pv_ds["cards"] if c["current"]], pv_ds["empty"]["status"], ds_card["badgeDisplay"], ds_card["z"]),
            )
            pvpage.screenshot(path=str(ART / "copilot-cards-light.png"))

            pvpage.locator('.cp-ai-card[data-agent="deepseek"]').click(); pvpage.wait_for_timeout(700)
            pv_dsflip = pv_state(pvpage)
            dsf = pv_dsflip["cards"][3]
            check(
                "flipping the current card still keeps its current-configuration state and saved config unchanged",
                dsf["flipped"] and dsf["pressed"] == "true" and dsf["current"] and dsf["currentAttr"] == "true" and dsf["backName"] == "DeepSeek" and dsf["backLogoSvg"]
                and pv_dsflip["config"] == pv_ds["config"] and pv_dsflip["ls"] == pv_ds["ls"] and pv_dsflip["settingsHidden"] and pv_dsflip["msgCount"] == 0,
                (dsf["flipped"], dsf["current"], pv_dsflip["config"]),
            )
            pvpage.screenshot(path=str(ART / "copilot-cards-current-flipped.png"))
            pvpage.locator('.cp-ai-card[data-agent="deepseek"]').click(); pvpage.wait_for_timeout(680)

            pvpage.locator("[data-act=theme]").click(); pvpage.wait_for_timeout(420)
            pv_dark = pv_state(pvpage)
            check(
                "cards adapt to dark theme while keeping the current DeepSeek highlight, logos and preview-only hint",
                pv_dark["theme"] == "dark" and [c["agent"] for c in pv_dark["cards"] if c["current"]] == ["deepseek"]
                and all(c["logoSvg"] and c["backLogoSvg"] and c["shadow"] and "rgba(" in c["shadow"] for c in pv_dark["cards"])
                and all(c["bg"] != cards0[i]["bg"] for i, c in enumerate(pv_dark["cards"]))
                and pv_dark["empty"]["status"] == "当前配置：DeepSeek" and "不会更改 API 配置" in pv_dark["empty"]["hint"]
                and pv_dark["cards"][3]["badgeDisplay"] == "flex" and pv_dark["scrollW"] <= pv_dark["innerW"],
                (pv_dark["theme"], [c["agent"] for c in pv_dark["cards"] if c["current"]], pv_dark["empty"]["status"]),
            )
            pvpage.screenshot(path=str(ART / "copilot-cards-dark.png"))
            pvpage.locator("[data-act=theme]").click(); pvpage.wait_for_timeout(320)

            # All six brands highlight in turn from automatic Base URL detection.
            brand_map = [
                ("https://api.deepseek.com/v1", "deepseek-flash", "deepseek", "DeepSeek"),
                ("https://api.openai.com/v1", "gpt-4o-mini", "openai", "OpenAI"),
                ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-flash", "gemini", "Google Gemini"),
                ("https://api.anthropic.com/v1", "claude-sonnet-4", "claude", "Anthropic Claude"),
                ("https://api.moonshot.cn/v1", "kimi-k2", "kimi", "Moonshot Kimi"),
                ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus", "qwen", "通义千问 Qwen"),
            ]
            map_ok, map_detail = True, {}
            for url, model, agent_id, label in brand_map:
                pv_save(url, model)
                snap = pv_state(pvpage)
                cur = [c["agent"] for c in snap["cards"] if c["current"]]
                map_detail[agent_id] = (cur, snap["empty"]["status"], snap["config"])
                map_ok = (map_ok and cur == [agent_id] and snap["empty"]["status"] == "当前配置：" + label
                          and snap["config"] == {"baseUrl": url, "model": model} and snap["settingsHidden"]
                          and all(c["logoSvg"] and c["backLogoSvg"] for c in snap["cards"]))
            check("all six brand cards highlight in turn as each real provider is configured via Base URL auto-detection", map_ok and len(map_detail) == 6, map_detail)

            pv_save("https://proxy.example.com/v1", "gpt-4o-mini")
            pv_px = pv_state(pvpage)
            check(
                "unrecognized compatible endpoint clears every card highlight and explains the provider is outside the displayed six",
                pv_px["config"] == {"baseUrl": "https://proxy.example.com/v1", "model": "gpt-4o-mini"}
                and not any(c["current"] for c in pv_px["cards"]) and all(c["currentData"] == "false" and c["badgeDisplay"] == "none" for c in pv_px["cards"])
                and pv_px["empty"]["status"] == "当前配置：通用 AI（不在展示中）" and pv_px["cards"][0]["shadow"] == cards0[0]["shadow"],
                (pv_px["config"], pv_px["empty"]["status"], [c["agent"] for c in pv_px["cards"] if c["current"]]),
            )

            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(130)
            pvpage.locator("#cpProviderSelect").select_option("moonshot"); pvpage.wait_for_timeout(100)
            pv_prev = pv_state(pvpage)
            check(
                "choosing a provider in settings previews its logo immediately without changing saved card highlights before submit",
                pv_prev["preview"]["provider"] == "moonshot" and pv_prev["preview"]["svg"] and "Moonshot" in pv_prev["hint"] and "手动选择" in pv_prev["hint"]
                and all(pv_prev["preview"]["html"] != c["svgHtml"] for c in pv_prev["cards"] if c["agent"] != "kimi")
                and not any(c["current"] for c in pv_prev["cards"]) and pv_prev["config"] == pv_px["config"],
                (pv_prev["preview"], pv_prev["hint"], pv_prev["empty"]["status"]),
            )
            pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(230)
            pv_man = pv_state(pvpage)
            check(
                "saving a manual provider overrides the unknown Base URL and highlights the matching brand card",
                pv_man["config"] == {"baseUrl": "https://proxy.example.com/v1", "model": "gpt-4o-mini", "provider": "moonshot"}
                and [c["agent"] for c in pv_man["cards"] if c["current"]] == ["kimi"]
                and pv_man["empty"]["status"] == "当前配置：Moonshot Kimi"
                and pv_man["cards"][4]["logoSvg"] and pv_man["cards"][4]["backLogoSvg"],
                (pv_man["config"], [c["agent"] for c in pv_man["cards"] if c["current"]], pv_man["empty"]["status"]),
            )

            pvpage.reload(wait_until="load"); pvpage.wait_for_timeout(800)
            open_panel(pvpage); pvpage.wait_for_timeout(280)
            pv_rl = pv_state(pvpage)
            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(150)
            pv_rls = pv_state(pvpage)
            check(
                "manual provider choice persists across reload, restores the Kimi card highlight and the settings selector",
                pv_rl["config"] == pv_man["config"] and [c["agent"] for c in pv_rl["cards"] if c["current"]] == ["kimi"]
                and pv_rl["empty"]["status"] == "当前配置：Moonshot Kimi"
                and pv_rls["sel"] == "moonshot" and pv_rls["preview"]["provider"] == "moonshot" and pv_rls["preview"]["svg"] and "手动选择" in pv_rls["hint"],
                (pv_rl["config"], [c["agent"] for c in pv_rl["cards"] if c["current"]], pv_rls["sel"], pv_rls["hint"]),
            )

            pv_save(base_url, "mock-model", "deepseek")
            pv_before_send = len(messages(pvpage))
            send(pvpage, "服务商头像测试")
            poll(lambda: len(messages(pvpage)), lambda n: n >= pv_before_send + 2, "provider avatar reply turn", timeout=10)
            wait_last_assistant(pvpage, lambda m: m["bubble"].strip() == "你好，世界" and not m["error"] and not m["typing"], "provider avatar reply", timeout=10)
            wait_idle(pvpage)
            pv_chat = pv_state(pvpage)
            pv_req = post_requests()[-1]
            pv_body = pv_req["body"] or {}
            ds_html = next(c["svgHtml"] for c in pv_ds["cards"] if c["agent"] == "deepseek")
            check(
                "assistant replies use the active provider logo avatar (light brand tile + official DeepSeek blue whale) while user messages keep their user avatar and the DeepSeek card stays current",
                len(pv_chat["assistant"]) == 1 and pv_chat["assistant"][0]["provider"] == "deepseek" and pv_chat["assistant"][0]["svg"]
                and pv_chat["assistant"][0]["html"] == ds_html and pv_chat["user"] == [{"text": "我", "svg": False}]
                and [c["agent"] for c in pv_chat["cards"] if c["current"]] == ["deepseek"] and pv_chat["empty"]["status"] == "当前配置：DeepSeek"
                and pv_chat["assistant"][0]["w"] == pv_chat["assistant"][0]["h"] == 23 and pv_chat["assistant"][0]["radius"] == "50%"
                and pv_chat["assistant"][0]["tone"] == "light" and pv_chat["assistant"][0]["cpA"] == "#4d6bfe"
                and "rgb(255, 255, 255)" in pv_chat["assistant"][0]["bg"] and not all(c in pv_chat["assistant"][0]["bg"] for c in gradient)
                and "M23.748 4.482" in pv_chat["assistant"][0]["html"] and "#4D6BFE" in pv_chat["assistant"][0]["html"]
                and pv_chat["assistant"][0]["color"] == "rgb(77, 107, 254)"
                and pv_chat["assistant"][0]["tone"] == next(c["logoTone"] for c in pv_chat["cards"] if c["agent"] == "deepseek"),
                (pv_chat["assistant"], pv_chat["assistant"][0]["html"] == ds_html if pv_chat["assistant"] else None, pv_chat["user"], [c["agent"] for c in pv_chat["cards"] if c["current"]]),
            )
            check(
                "card preview / provider choice never changes API path, request body shape or key handling",
                pv_req["path"] == "/v1/chat/completions" and pv_body.get("model") == "mock-model" and pv_body.get("stream") is True
                and "provider" not in pv_body and SECRET not in json.dumps(pv_body, ensure_ascii=False) and pv_req.get("authorization") == "Bearer " + SECRET,
                {"path": pv_req["path"], "model": pv_body.get("model"), "keys": sorted(pv_body.keys()) if isinstance(pv_body, dict) else None},
            )

            pv_save("https://api.openai.com/v1", "mock-model", "auto")
            pv_oa2 = pv_state(pvpage)
            pv_save("https://api.deepseek.com/v1", "mock-model", "auto")
            pv_ds2 = pv_state(pvpage)
            pv_save("https://unknown.example.com/v1", "mock-model", "auto")
            pv_uk2 = pv_state(pvpage)
            check(
                "saving API config switches the highlighted brand card and existing assistant avatars together without reload or losing messages",
                all(s["msgCount"] == 2 and len(s["assistant"]) == 1 for s in (pv_oa2, pv_ds2, pv_uk2))
                and [c["agent"] for c in pv_oa2["cards"] if c["current"]] == ["openai"] and pv_oa2["assistant"][0]["provider"] == "openai"
                and pv_oa2["assistant"][0]["html"] == next(c["svgHtml"] for c in pv_oa2["cards"] if c["agent"] == "openai")
                and [c["agent"] for c in pv_ds2["cards"] if c["current"]] == ["deepseek"] and pv_ds2["assistant"][0]["provider"] == "deepseek"
                and pv_ds2["assistant"][0]["html"] == ds_html
                and not any(c["current"] for c in pv_uk2["cards"]) and pv_uk2["assistant"][0]["provider"] == "generic"
                and pv_uk2["assistant"][0]["html"] == pv0s["preview"]["html"]
                and pv_oa2["config"] == {"baseUrl": "https://api.openai.com/v1", "model": "mock-model"}
                and pv_ds2["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "mock-model"}
                and pv_uk2["config"] == {"baseUrl": "https://unknown.example.com/v1", "model": "mock-model"}
                and pv_oa2["empty"]["status"] == "当前配置：OpenAI" and pv_ds2["empty"]["status"] == "当前配置：DeepSeek"
                and pv_uk2["empty"]["status"] == "当前配置：通用 AI（不在展示中）",
                ([s["empty"]["status"] for s in (pv_oa2, pv_ds2, pv_uk2)], [s["assistant"][0]["provider"] for s in (pv_oa2, pv_ds2, pv_uk2)], pv_uk2["config"]),
            )

            pv_save("https://api.deepseek.com/v1", "mock-model", "anthropic")
            pv_man2 = pv_state(pvpage)
            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(130)
            pvpage.locator("#cpProviderSelect").select_option("auto"); pvpage.wait_for_timeout(70)
            pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(230)
            pv_auto2 = pv_state(pvpage)
            check(
                "manual selection overrides a recognized Base URL card, and switching back to auto restores URL detection",
                pv_man2["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "mock-model", "provider": "anthropic"}
                and [c["agent"] for c in pv_man2["cards"] if c["current"]] == ["claude"] and pv_man2["empty"]["status"] == "当前配置：Anthropic Claude"
                and pv_man2["assistant"][0]["provider"] == "anthropic" and pv_man2["assistant"][0]["html"] != ds_html
                and pv_auto2["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "mock-model"}
                and [c["agent"] for c in pv_auto2["cards"] if c["current"]] == ["deepseek"] and pv_auto2["empty"]["status"] == "当前配置：DeepSeek"
                and pv_auto2["assistant"][0]["provider"] == "deepseek" and pv_auto2["assistant"][0]["html"] == ds_html and pv_auto2["sel"] == "auto"
                and pv_auto2["orbIcons"] == 0 and not pv_auto2["header"]["hasOrb"],
                (pv_man2["config"], [c["agent"] for c in pv_man2["cards"] if c["current"]], pv_auto2["config"], [c["agent"] for c in pv_auto2["cards"] if c["current"]], pv_auto2["sel"]),
            )
            # ------------------------------------------------------------------
            # 1d. Official brand logos, extended providers, custom brand & logo
            # ------------------------------------------------------------------
            print("\n== official brand logos, extended providers, custom brand & logo ==")
            official_markers = {
                "openai": ("0 0 611 611", ["#0d0d0f", "M252.794 108.802"]),
                "claude": ("0 0 256 257", ["#D97757", "m50.228 170.321"]),
                "gemini": ("0 0 24 24", ["#3186FF", "lobe-icons-gemini"]),
                "deepseek": ("0 0 24 24", ["#4D6BFE", "M23.748 4.482"]),
                "kimi": ("0 0 24 24", ["#1783FF", 'fill="#0d0d0f"']),
                "qwen": ("0 0 24 24", ["M12.604 1.34", "5.81 10.156"]),
            }
            off_ok, off_detail = True, {}
            for c in cards0:
                vb, marks = official_markers[c["agent"]]
                rec = {
                    "vb": c["vb"], "hasVb": ('viewBox="' + vb + '"') in c["svgHtml"],
                    "marks": [(m, m in c["svgHtml"]) for m in marks], "tone": c["logoTone"], "backTone": c["backLogoTone"],
                    "logoBg": c["logoBg"][:90], "logoBorder": c["logoBorder"], "logoColor": c["logoColor"],
                }
                off_detail[c["agent"]] = rec
                off_ok = (off_ok and rec["hasVb"] and all(m in c["svgHtml"] and m in c["backSvgHtml"] for m in marks)
                          and c["logoTone"] == "light" and c["backLogoTone"] == "light"
                          and "rgb(255, 255, 255)" in c["logoBg"] and c["logoBorder"] != "rgba(0, 0, 0, 0)")
            check(
                "all six cards show official full-colour brand logos on light brand-tinted tiles (OpenAI blossom, Claude star, Gemini gradient sparkle, DeepSeek blue whale, Kimi K, Qwen knot)",
                off_ok, off_detail,
            )

            pv_opts = pv_state(pvpage)
            check(
                "provider selector exposes every built-in provider plus auto, custom brand and generic fallback without limiting integrations to the six displayed cards",
                pv_opts["options"][:1] == ["auto"] and pv_opts["options"][-2:] == ["custom", "generic"] and len(pv_opts["options"]) == 25
                and all(k in pv_opts["options"] for k in ("openai", "anthropic", "gemini", "deepseek", "moonshot", "qwen", "xai", "mistral", "zhipu", "meta", "huggingface", "openrouter", "perplexity", "ollama", "groq", "together", "cohere", "minimax", "siliconcloud", "cerebras", "fireworks", "lmstudio")),
                pv_opts["options"],
            )

            brand_labels = {
                "openai": ("openai", "OpenAI", "#10a37f"), "anthropic": ("claude", "Anthropic Claude", "#e07a5f"),
                "gemini": ("gemini", "Google Gemini", "#4285f4"), "deepseek": ("deepseek", "DeepSeek", "#4d6bfe"),
                "moonshot": ("kimi", "Moonshot Kimi", "#312e81"), "qwen": ("qwen", "通义千问 Qwen", "#615ced"),
            }
            brand_markers = {"openai": "M252.794 108.802", "anthropic": "#D97757", "gemini": "lobe-icons-gemini", "deepseek": "M23.748 4.482", "moonshot": "#1783FF", "qwen": "M12.604 1.34"}
            brand_ok, brand_detail = True, {}
            for pid, (agent_id, label, color) in brand_labels.items():
                if pvpage.locator("#cpSettingsView").is_hidden():
                    pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(130)
                pvpage.locator("#cpProviderSelect").select_option(pid); pvpage.wait_for_timeout(90)
                pre = pv_state(pvpage)
                prev = pre["preview"]; card = next(c for c in pre["cards"] if c["agent"] == agent_id)
                pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(200)
                after = pv_state(pvpage)
                av = after["assistant"][0] if after["assistant"] else {}
                mark = brand_markers[pid]
                rec = {
                    "preview": (prev["provider"], prev["tone"], prev["logo"], prev["cpA"], prev["color"], prev["svgW"], prev["svgH"], mark in prev["html"], prev["bg"] == card["logoBg"], prev["color"] == card["logoColor"]),
                    "avatar": (av.get("provider"), av.get("tone"), av.get("logo"), av.get("cpA"), av.get("color"), mark in av.get("html", ""), av.get("bg") == card["logoBg"], av.get("svgW")),
                    "cur": [c["agent"] for c in after["cards"] if c["current"]], "status": after["empty"]["status"], "hint": pre["hint"], "config": after["config"],
                }
                brand_detail[pid] = rec
                brand_ok = (brand_ok and prev["provider"] == pid and prev["tone"] == "light" and prev["logo"] == "" and prev["cpA"] == color
                            and prev["svg"] and not prev["img"] and prev["w"] == prev["h"] == 30 and prev["svgW"] == prev["svgH"] == 15 and prev["radius"] == "50%"
                            and mark in prev["html"] and "rgb(255, 255, 255)" in prev["bg"] and prev["bg"] == card["logoBg"] and prev["color"] == card["logoColor"]
                            and "手动选择" in pre["hint"] and card["logoTone"] == "light"
                            and av.get("provider") == pid and av.get("tone") == "light" and av.get("cpA") == color and av.get("color") == card["logoColor"]
                            and mark in av.get("html", "") and av.get("bg") == card["logoBg"] and av.get("w") == av.get("h") == 23 and av.get("radius") == "50%"
                            and rec["cur"] == [agent_id] and rec["status"] == "当前配置：" + label
                            and after["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "mock-model", "provider": pid})
            check(
                "card logo tile, settings preview and assistant avatar share the same official brand logo, light tile, brand colour and data-tone for all six brands when switching configuration",
                brand_ok, brand_detail,
            )

            ext_map = [
                ("https://api.openai.com/v1", "openai"), ("https://api.deepseek.com/v1", "deepseek"),
                ("https://api.anthropic.com/v1", "anthropic"), ("https://claude.com/api/v1", "anthropic"),
                ("https://generativelanguage.googleapis.com/v1beta/openai", "gemini"), ("https://us-central1-aiplatform.googleapis.com/v1", "gemini"),
                ("https://api.x.ai/v1", "xai"), ("https://api.mistral.ai/v1", "mistral"),
                ("https://api.moonshot.cn/v1", "moonshot"), ("https://api.kimi.ai/v1", "moonshot"),
                ("https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen"), ("https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "qwen"), ("https://api.qwencloud.com/v1", "qwen"),
                ("https://open.bigmodel.cn/api/paas/v4", "zhipu"), ("https://api.zhipuai.cn/v1", "zhipu"),
                ("https://api.llama.com/v1", "meta"), ("https://router.huggingface.co/v1", "huggingface"), ("https://hf.co/v1", "huggingface"),
                ("https://openrouter.ai/api/v1", "openrouter"), ("https://api.perplexity.ai", "perplexity"), ("http://localhost:11434/v1", "ollama"),
                ("https://api.groq.com/openai/v1", "groq"), ("https://api.together.xyz/v1", "together"), ("https://api.together.ai/v1", "together"),
                ("https://api.cohere.ai/v1", "cohere"), ("https://api.minimax.io/v1", "minimax"), ("https://api.minimax.chat/v1", "minimax"),
                ("https://api.siliconflow.cn/v1", "siliconcloud"), ("https://api.siliconcloud.com/v1", "siliconcloud"),
                ("https://api.cerebras.ai/v1", "cerebras"), ("https://api.fireworks.ai/inference/v1", "fireworks"),
                ("http://localhost:1234/v1", "lmstudio"), ("https://lmstudio.ai/api/v1", "lmstudio"),
            ]
            if pvpage.locator("#cpSettingsView").is_hidden():
                pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(130)
            pvpage.locator("#cpProviderSelect").select_option("auto"); pvpage.wait_for_timeout(60)
            ext_ok, ext_detail, seen_icons = True, {}, {}
            for url, expected in ext_map:
                pvpage.locator("#cpBaseUrl").fill(url); pvpage.wait_for_timeout(55)
                st = pv_state(pvpage); prev = st["preview"]
                ext_detail[url] = (prev["provider"], prev["tone"], st["hint"])
                ext_ok = ext_ok and prev["provider"] == expected and prev["tone"] == "light" and prev["svg"] and "自动识别" in st["hint"]
                seen_icons.setdefault(expected, prev["html"])
            for url in ("https://proxy.example.com/v1", "https://api.groq.example.com/v1", "https://notdeepseek.com/v1"):
                pvpage.locator("#cpBaseUrl").fill(url); pvpage.wait_for_timeout(55)
                st = pv_state(pvpage); prev = st["preview"]
                ext_detail[url] = (prev["provider"], prev["tone"], st["hint"])
                ext_ok = ext_ok and prev["provider"] == "generic" and prev["tone"] == "brand" and "未识别" in st["hint"] and prev["html"] == pv0s["preview"]["html"]
            check(
                "Base URL detection maps all 22 built-in OpenAI-compatible providers (including extended hosts) to distinct local official logos and falls back to generic for unknown hosts",
                ext_ok and len(seen_icons) == 22 and len(set(seen_icons.values())) == 22, ext_detail,
            )

            pvpage.locator("#cpBaseUrl").fill("https://api.groq.com/openai/v1")
            pvpage.locator("#cpModel").fill("llama-3.3-70b")
            pvpage.locator("#cpProviderSelect").select_option("auto"); pvpage.wait_for_timeout(70)
            pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(210)
            pv_groq = pv_state(pvpage)
            check(
                "an extended provider saved from Base URL highlights no default card, labels itself as outside the deck and switches assistant avatars to its official logo",
                pv_groq["config"] == {"baseUrl": "https://api.groq.com/openai/v1", "model": "llama-3.3-70b"}
                and not any(c["current"] for c in pv_groq["cards"]) and len(pv_groq["cards"]) == 6
                and pv_groq["empty"]["status"] == "当前配置：Groq（不在展示中）"
                and len(pv_groq["assistant"]) == 1 and pv_groq["assistant"][0]["provider"] == "groq" and pv_groq["assistant"][0]["tone"] == "light"
                and "#F55036" in pv_groq["assistant"][0]["html"] and pv_groq["assistant"][0]["cpA"] == "#f55036"
                and pv_groq["header"]["brandMedia"] == 0 and not pv_groq["header"]["hasOrb"],
                (pv_groq["config"], pv_groq["empty"]["status"], pv_groq["assistant"]),
            )

            pv_save("https://proxy.example.com/v1", "deepseek-chat", "auto"); pvpage.wait_for_timeout(120)
            pv_named = pv_state(pvpage)
            check(
                "an unknown endpoint whose model is named after a brand still falls back to the generic AI avatar (recognition never reads the model name)",
                pv_named["empty"]["status"] == "当前配置：通用 AI（不在展示中）" and pv_named["assistant"][0]["provider"] == "generic"
                and pv_named["assistant"][0]["tone"] == "brand" and pv_named["assistant"][0]["html"] == pv0s["preview"]["html"]
                and not any(c["current"] for c in pv_named["cards"]),
                (pv_named["config"], pv_named["empty"]["status"], pv_named["assistant"]),
            )

            if pvpage.locator("#cpSettingsView").is_hidden():
                pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(130)
            pvpage.locator("#cpProviderSelect").select_option("custom"); pvpage.wait_for_timeout(100)
            pv_c0 = pv_state(pvpage)
            check(
                "choosing custom brand reveals name/logo fields, keeps generic AI icon preview with default name when nothing is entered, and does not touch saved config yet",
                pv_c0["custom"]["visible"] and pv_c0["custom"]["name"] == "" and not pv_c0["custom"]["nameDisabled"] and not pv_c0["custom"]["pickDisabled"]
                and pv_c0["custom"]["logoName"] == "未选择 Logo" and pv_c0["custom"]["logoKind"] == "" and not pv_c0["custom"]["clearVis"]
                and "SVG" in pv_c0["custom"]["hint"]
                and pv_c0["preview"]["provider"] == "custom" and pv_c0["preview"]["tone"] == "brand" and pv_c0["preview"]["svg"] and not pv_c0["preview"]["img"]
                and pv_c0["preview"]["html"] == pv0s["preview"]["html"] and pv_c0["preview"]["cpA"] == ""
                and "自定义 AI" in pv_c0["hint"] and "自定义品牌" in pv_c0["hint"]
                and pv_c0["config"] == pv_named["config"] and not any(c["current"] for c in pv_c0["cards"]),
                (pv_c0["custom"], pv_c0["preview"], pv_c0["hint"], pv_c0["config"]),
            )

            pvpage.locator("#cpCustomName").fill("  我的 超级 AI <b>  "); pvpage.wait_for_timeout(90)
            pv_c1 = pv_state(pvpage)
            pvpage.locator("#cpCustomName").fill("ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"); pvpage.wait_for_timeout(90)
            pv_c2 = pv_state(pvpage)
            check(
                "custom brand name is trimmed, whitespace-collapsed, stripped of angle brackets and truncated to 24 characters before preview",
                pv_c1["custom"]["name"] == "  我的 超级 AI <b>  " and "使用自定义品牌：我的 超级 AI b（未上传 Logo" in pv_c1["hint"]
                and "ABCDEFGHIJKLMNOPQRSTUVWX（" in pv_c2["hint"] and "ABCDEFGHIJKLMNOPQRSTUVWXY" not in pv_c2["hint"],
                (pv_c1["hint"], pv_c2["hint"]),
            )
            pvpage.locator("#cpCustomName").fill("  我的 超级 AI  "); pvpage.wait_for_timeout(80)
            pvpage.locator("#cpBaseUrl").fill(base_url); pvpage.locator("#cpModel").fill("mock-model"); pvpage.locator("#cpApiKey").fill(SECRET); pvpage.wait_for_timeout(60)
            pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(220)
            pv_cs = pv_state(pvpage)
            check(
                "saving a custom brand without a logo stores only the cleaned name, shows the custom-brand status, keeps all six default cards unhighlighted and switches avatars to the generic AI icon",
                pv_cs["config"] == {"baseUrl": base_url, "model": "mock-model", "provider": "custom", "providerName": "我的 超级 AI"}
                and "providerLogo" not in pv_cs["config"] and pv_cs["ss"] == SECRET and SECRET not in pv_cs["ls"]
                and pv_cs["empty"]["status"] == "当前配置：我的 超级 AI（自定义品牌）" and pv_cs["settingsHidden"]
                and not any(c["current"] for c in pv_cs["cards"]) and len(pv_cs["cards"]) == 6
                and all(c["logoSvg"] and c["logoTone"] == "light" for c in pv_cs["cards"])
                and len(pv_cs["assistant"]) == 1 and pv_cs["assistant"][0]["provider"] == "custom" and pv_cs["assistant"][0]["tone"] == "brand"
                and pv_cs["assistant"][0]["logo"] == "" and pv_cs["assistant"][0]["svg"] and not pv_cs["assistant"][0]["img"]
                and pv_cs["assistant"][0]["html"] == pv0s["preview"]["html"] and pv_cs["assistant"][0]["cpA"] == ""
                and pv_cs["header"]["brandMedia"] == 0 and not pv_cs["header"]["hasOrb"],
                (pv_cs["config"], pv_cs["empty"]["status"], pv_cs["assistant"], pv_cs["cards"][0]["logoTone"]),
            )

            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(150)
            pv_cs_open = pv_state(pvpage)
            check(
                "reopening settings restores the saved custom brand name, selector and enabled fields while previewing the same custom avatar",
                pv_cs_open["sel"] == "custom" and pv_cs_open["custom"]["visible"] and pv_cs_open["custom"]["name"] == "我的 超级 AI"
                and not pv_cs_open["custom"]["nameDisabled"] and pv_cs_open["custom"]["logoName"] == "未选择 Logo" and not pv_cs_open["custom"]["clearVis"]
                and pv_cs_open["preview"]["provider"] == "custom" and pv_cs_open["preview"]["tone"] == "brand" and pv_cs_open["preview"]["html"] == pv0s["preview"]["html"]
                and "我的 超级 AI" in pv_cs_open["hint"],
                (pv_cs_open["sel"], pv_cs_open["custom"], pv_cs_open["hint"]),
            )

            bad_svg = (
                '<svg width="64" height="64" onload="window.__x=1">'
                '<script>window.__pwned=true</script>'
                '<style>path{fill:url(https://evil.example/x.svg)}</style>'
                '<foreignObject width="64" height="64"><div xmlns="http://www.w3.org/1999/xhtml">bad</div></foreignObject>'
                '<defs><linearGradient id="g1" x1="0" y1="0" x2="1" y2="0"><stop offset="0" stop-color="#FF5F6D"/><stop offset="1" stop-color="#FFC371"/></linearGradient></defs>'
                '<a href="javascript:alert(1)"><path d="M4 32 L32 6 L60 32 Z" fill="url(#g1)" onclick="alert(2)"/></a>'
                '<path d="M8 48 L32 28 L56 48 Z" fill="url(#g1)"/>'
                '<g style="fill:url(https://tracker.example/t.svg)" opacity="0.9"><circle cx="32" cy="44" r="8" fill="#22d3ee"/></g>'
                '<image href="https://evil.example/x.png" width="10" height="10"/>'
                '<rect x="0" y="0" width="4" height="4" fill="url(javascript:alert(3))"/>'
                '</svg>'
            )
            pvpage.locator("#cpCustomLogoFile").set_input_files({"name": "brand.svg", "mimeType": "image/svg+xml", "buffer": bad_svg.encode("utf-8")})
            pv_svg = poll(lambda: pv_state(pvpage), lambda s: s["preview"]["logo"] == "svg" and s["custom"]["logoKind"] == "svg", "custom svg logo loaded", timeout=5)
            icon_svg = pv_svg["preview"]["html"]
            low = icon_svg.lower()
            pwn = pvpage.evaluate("() => ({pwned: typeof window.__pwned !== 'undefined', x: typeof window.__x !== 'undefined'})")
            check(
                "uploading an SVG logo sanitizes scripts, event handlers, styles, foreignObject, links, images and external/javascript URLs, adds a viewBox and previews it on a light neutral tile",
                pv_svg["preview"]["provider"] == "custom" and pv_svg["preview"]["tone"] == "light" and pv_svg["preview"]["logo"] == "svg"
                and pv_svg["preview"]["svg"] and not pv_svg["preview"]["img"] and pv_svg["preview"]["cpA"] == "#64748b"
                and 'viewBox="0 0 64 64"' in icon_svg and "<path" in icon_svg and "#FF5F6D" in icon_svg and "url(#g1-" in icon_svg and "url(#g1)" not in icon_svg
                and "<script" not in low and "onload" not in low and "onclick" not in low and "<style" not in low and "foreignobject" not in low
                and "javascript:" not in low and "https://" not in low and "evil.example" not in low and "tracker.example" not in low
                and "<image" not in low and "<a " not in low and "window.__pwned" not in icon_svg
                and not pwn["pwned"] and not pwn["x"]
                and pv_svg["custom"]["logoName"] == "brand.svg" and pv_svg["custom"]["clearVis"] and "SVG" in pv_svg["custom"]["hint"]
                and pv_svg["preview"]["svgW"] > 18 and pv_svg["preview"]["svgW"] == pv_svg["preview"]["svgH"]
                and "rgb(255, 255, 255)" in pv_svg["preview"]["bg"]
                and pv_svg["config"]["providerName"] == "我的 超级 AI" and "providerLogo" not in pv_svg["config"],
                (icon_svg[:400], pv_svg["preview"], pv_svg["custom"], pwn),
            )

            pvpage.locator("#cpCustomName").fill("极光工作台"); pvpage.wait_for_timeout(80)
            pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(230)
            pv_svg_saved = pv_state(pvpage)
            cfg_svg = pv_svg_saved["config"]
            logo_cfg = cfg_svg.get("providerLogo", "")
            av_svg = pv_svg_saved["assistant"][0] if pv_svg_saved["assistant"] else {}
            check(
                "saving the sanitized SVG custom brand persists it locally, updates the status and immediately syncs the existing assistant avatar without touching cards",
                cfg_svg.get("provider") == "custom" and cfg_svg.get("providerName") == "极光工作台" and cfg_svg.get("baseUrl") == base_url and cfg_svg.get("model") == "mock-model"
                and logo_cfg.startswith("<svg") and 'viewBox="0 0 64 64"' in logo_cfg and "#FF5F6D" in logo_cfg and "url(#g1" in logo_cfg
                and "<script" not in logo_cfg.lower() and "onload" not in logo_cfg.lower() and "https://" not in logo_cfg.lower() and "javascript:" not in logo_cfg.lower()
                and pv_svg_saved["empty"]["status"] == "当前配置：极光工作台（自定义品牌）" and not any(c["current"] for c in pv_svg_saved["cards"])
                and av_svg.get("provider") == "custom" and av_svg.get("tone") == "light" and av_svg.get("logo") == "svg" and av_svg.get("cpA") == "#64748b"
                and av_svg.get("svg") and not av_svg.get("img") and "<svg" in av_svg.get("html", "") and 'viewBox="0 0 64 64"' in av_svg.get("html", "")
                and "url(#g1-" in av_svg.get("html", "") and "url(#g1)" not in av_svg.get("html", "")
                and "rgb(255, 255, 255)" in av_svg.get("bg", "") and av_svg.get("w") == av_svg.get("h") == 23 and av_svg.get("radius") == "50%",
                (cfg_svg.get("providerName"), logo_cfg[:120], pv_svg_saved["empty"]["status"], av_svg),
            )
            map_clean = pvpage.evaluate("() => ({data: JSON.stringify(MindCanvas.getData()), html: MindCanvas.exportHTML(), md: MindCanvas.toMarkdownFull(), opml: MindCanvas.toOpml(), svg: MindCanvas.exportSVG()})")
            check(
                "custom brand name and logo never enter mind-map data or exports",
                all("极光工作台" not in x and "#FF5F6D" not in x and "data:image/png;base64" not in x for x in map_clean.values()),
                {k: len(v) for k, v in map_clean.items()},
            )

            pv_before_custom = len(messages(pvpage))
            send(pvpage, "自定义 SVG 品牌测试")
            poll(lambda: len(messages(pvpage)), lambda n: n >= pv_before_custom + 2, "custom svg chat reply", timeout=10)
            wait_last_assistant(pvpage, lambda m: m["bubble"].strip() == "你好，世界" and not m["error"] and not m["typing"], "custom svg chat reply", timeout=10)
            wait_idle(pvpage)
            pv_chat_c = pv_state(pvpage)
            req_c = post_requests()[-1]; body_c = req_c["body"] or {}
            avs = pv_chat_c["assistant"]
            ids_per_msg = [re.findall(r'id="([^"]+)"', a["html"]) for a in avs]
            check(
                "under a custom brand, replies keep the Chat Completions body/headers unchanged, keep custom name/logo out of the request, and render uniquely scoped SVG ids on every assistant avatar",
                len(avs) == 2 and all(a["provider"] == "custom" and a["tone"] == "light" and a["logo"] == "svg" and "url(#g1-" in a["html"] for a in avs)
                and all(ids and not (set(ids) & set(ids_per_msg[0])) for ids in ids_per_msg[1:])
                and req_c["path"] == "/v1/chat/completions" and req_c["authorization"] == "Bearer " + SECRET
                and sorted(body_c.keys()) == ["messages", "model", "stream"] and body_c.get("model") == "mock-model" and body_c.get("stream") is True
                and "极光工作台" not in json.dumps(body_c, ensure_ascii=False) and "providerLogo" not in body_c and "providerName" not in body_c
                and SECRET not in json.dumps(body_c, ensure_ascii=False) and "#FF5F6D" not in json.dumps(body_c, ensure_ascii=False)
                and pv_chat_c["empty"]["status"] == "当前配置：极光工作台（自定义品牌）" and not any(c["current"] for c in pv_chat_c["cards"]),
                ([a["provider"] for a in avs], ids_per_msg, sorted(body_c.keys()) if isinstance(body_c, dict) else None, pv_chat_c["empty"]["status"]),
            )

            PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAIAAABLbSncAAAAIElEQVR4nGP8f7iQYc4fhhQWNJIJqyhDCgsTVtGB1gEATCJB2/rPN6UAAAAASUVORK5CYII="
            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(150)
            pv_open = pv_state(pvpage)
            check(
                "reopening settings for a saved SVG custom brand restores name, saved-logo label, clear control and sanitized logo preview",
                pv_open["sel"] == "custom" and pv_open["custom"]["visible"] and pv_open["custom"]["name"] == "极光工作台"
                and pv_open["custom"]["logoKind"] == "svg" and pv_open["custom"]["clearVis"] and "已保存的 Logo" in pv_open["custom"]["logoName"]
                and pv_open["preview"]["provider"] == "custom" and pv_open["preview"]["tone"] == "light" and pv_open["preview"]["logo"] == "svg"
                and 'viewBox="0 0 64 64"' in pv_open["preview"]["html"] and "极光工作台" in pv_open["hint"],
                (pv_open["sel"], pv_open["custom"], pv_open["preview"]["provider"]),
            )

            pvpage.locator("#cpCustomLogoFile").set_input_files({"name": "pixel.png", "mimeType": "image/png", "buffer": base64.b64decode(PNG_B64)})
            pv_png = poll(lambda: pv_state(pvpage), lambda s: s["preview"]["logo"] == "img" and s["custom"]["logoName"] == "pixel.png", "custom png logo loaded", timeout=5)
            check(
                "uploading a PNG logo previews it as an inline base64 image on the light tile without altering the saved config",
                pv_png["preview"]["provider"] == "custom" and pv_png["preview"]["tone"] == "light" and pv_png["preview"]["logo"] == "img"
                and pv_png["preview"]["img"] and not pv_png["preview"]["svg"] and pv_png["preview"]["cpA"] == "#64748b"
                and pv_png["preview"]["html"].startswith('<img src="data:image/png;base64,')
                and pv_png["custom"]["logoKind"] == "img" and pv_png["custom"]["clearVis"]
                and pv_png["config"]["providerName"] == "极光工作台" and pv_png["config"]["providerLogo"].startswith("<svg"),
                (pv_png["preview"], pv_png["custom"]),
            )
            pvpage.screenshot(path=str(ART / "copilot-custom-settings.png"))

            pvpage.locator("#cpCustomLogoFile").set_input_files({"name": "notes.txt", "mimeType": "text/plain", "buffer": b"not a logo"})
            pv_bad1 = poll(lambda: pv_state(pvpage), lambda s: "仅支持" in s["custom"]["msg"], "unsupported logo type message", timeout=4)
            bad_svg2 = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
            pvpage.locator("#cpCustomLogoFile").set_input_files({"name": "empty.svg", "mimeType": "image/svg+xml", "buffer": bad_svg2})
            pv_bad2 = poll(lambda: pv_state(pvpage), lambda s: "无法读取该 SVG" in s["custom"]["msg"], "empty svg logo message", timeout=4)
            check(
                "unsupported or script-only logo files are rejected with a clear error while the previously selected draft logo stays intact",
                "仅支持 SVG、PNG、JPEG 或 WebP" in pv_bad1["custom"]["msg"] and "无法读取该 SVG" in pv_bad2["custom"]["msg"]
                and pv_bad2["preview"]["logo"] == "img" and pv_bad2["custom"]["logoName"] == "pixel.png"
                and pv_bad2["preview"]["img"] and pv_bad2["config"]["providerLogo"].startswith("<svg"),
                (pv_bad1["custom"]["msg"], pv_bad2["custom"]["msg"], pv_bad2["custom"]["logoName"]),
            )

            pvpage.locator("#cpCustomName").fill("像素工坊"); pvpage.wait_for_timeout(80)
            pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(230)
            pv_png_saved = pv_state(pvpage)
            cfg_png = pv_png_saved["config"]
            av_png = pv_png_saved["assistant"][0] if pv_png_saved["assistant"] else {}
            check(
                "saving a custom PNG logo stores it as a validated base64 data URL in local config and switches all assistant avatars to the image logo on the light tile",
                cfg_png.get("provider") == "custom" and cfg_png.get("providerName") == "像素工坊" and cfg_png.get("providerLogo", "").startswith("data:image/png;base64,")
                and cfg_png.get("baseUrl") == base_url and pv_png_saved["ss"] == SECRET and SECRET not in pv_png_saved["ls"]
                and pv_png_saved["empty"]["status"] == "当前配置：像素工坊（自定义品牌）" and not any(c["current"] for c in pv_png_saved["cards"])
                and len(pv_png_saved["assistant"]) == 2 and all(a["provider"] == "custom" and a["tone"] == "light" and a["logo"] == "img" and a["img"]
                    and a["html"].startswith('<img src="data:image/png;base64,') and not a["svg"] for a in pv_png_saved["assistant"])
                and av_png.get("bg") != "" and "rgb(255, 255, 255)" in av_png.get("bg", "") and av_png.get("w") == av_png.get("h") == 23,
                (cfg_png.get("providerName"), cfg_png.get("providerLogo", "")[:40], pv_png_saved["empty"]["status"], pv_png_saved["assistant"][0]["logo"] if pv_png_saved["assistant"] else None),
            )
            pvpage.screenshot(path=str(ART / "copilot-custom-brand.png"))

            pvpage.reload(wait_until="load"); pvpage.wait_for_timeout(800)
            open_panel(pvpage); pvpage.wait_for_timeout(300)
            pv_rl2 = pv_state(pvpage)
            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(150)
            pv_rl2s = pv_state(pvpage)
            check(
                "custom PNG brand, name and logo persist across reload; selector, fields and preview restore while the deck stays on the six default cards",
                pv_rl2["config"] == cfg_png and pv_rl2["empty"]["status"] == "当前配置：像素工坊（自定义品牌）" and not any(c["current"] for c in pv_rl2["cards"])
                and pv_rl2s["sel"] == "custom" and pv_rl2s["custom"]["visible"] and pv_rl2s["custom"]["name"] == "像素工坊"
                and pv_rl2s["custom"]["logoKind"] == "img" and pv_rl2s["custom"]["clearVis"] and "已保存的 Logo" in pv_rl2s["custom"]["logoName"]
                and pv_rl2s["preview"]["provider"] == "custom" and pv_rl2s["preview"]["tone"] == "light" and pv_rl2s["preview"]["logo"] == "img"
                and pv_rl2s["preview"]["img"] and pv_rl2s["preview"]["html"].startswith('<img src="data:image/png;base64,')
                and "像素工坊" in pv_rl2s["hint"] and "自定义 Logo" in pv_rl2s["hint"],
                (pv_rl2["config"].get("providerName"), pv_rl2["empty"]["status"], pv_rl2s["custom"], pv_rl2s["hint"]),
            )

            pvpage.locator("#cpSettingsCancel").click(); pvpage.wait_for_timeout(140)
            send(pvpage, "重载后的自定义品牌")
            poll(lambda: len(messages(pvpage)), lambda n: n >= 2, "post-reload custom reply", timeout=10)
            wait_last_assistant(pvpage, lambda m: m["bubble"].strip() == "你好，世界" and not m["error"] and not m["typing"], "post-reload custom reply", timeout=10)
            wait_idle(pvpage)
            pv_rl_chat = pv_state(pvpage)
            req_rl = post_requests()[-1]; body_rl = req_rl["body"] or {}
            check(
                "after reload the persisted custom brand drives the new assistant avatar and still sends an unchanged Chat Completions request",
                len(pv_rl_chat["assistant"]) == 1 and pv_rl_chat["assistant"][0]["provider"] == "custom" and pv_rl_chat["assistant"][0]["tone"] == "light"
                and pv_rl_chat["assistant"][0]["logo"] == "img" and pv_rl_chat["assistant"][0]["img"] and pv_rl_chat["assistant"][0]["html"].startswith('<img src="data:image/png;base64,')
                and sorted(body_rl.keys()) == ["messages", "model", "stream"] and req_rl["path"] == "/v1/chat/completions" and req_rl["authorization"] == "Bearer " + SECRET
                and "像素工坊" not in json.dumps(body_rl, ensure_ascii=False) and "data:image" not in json.dumps(body_rl, ensure_ascii=False)
                and pv_rl_chat["empty"]["status"] == "当前配置：像素工坊（自定义品牌）",
                (pv_rl_chat["assistant"], sorted(body_rl.keys()), pv_rl_chat["empty"]["status"]),
            )

            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(150)
            pvpage.locator("#cpCustomLogoClear").click(); pvpage.wait_for_timeout(110)
            pv_clear = pv_state(pvpage)
            check(
                "clearing the custom logo immediately previews the generic AI icon on the brand gradient while keeping the custom name",
                pv_clear["preview"]["provider"] == "custom" and pv_clear["preview"]["tone"] == "brand" and pv_clear["preview"]["svg"]
                and not pv_clear["preview"]["img"] and pv_clear["preview"]["logo"] == "" and pv_clear["preview"]["html"] == pv0s["preview"]["html"]
                and pv_clear["preview"]["cpA"] == "" and all(c in pv_clear["preview"]["bg"] for c in gradient)
                and pv_clear["custom"]["logoName"] == "未选择 Logo" and pv_clear["custom"]["logoKind"] == "" and not pv_clear["custom"]["clearVis"]
                and pv_clear["config"].get("providerLogo", "").startswith("data:image/png;base64,") and "像素工坊" in pv_clear["hint"],
                (pv_clear["preview"], pv_clear["custom"], pv_clear["hint"]),
            )
            pvpage.locator("#cpSettingsSave").click(); pvpage.wait_for_timeout(230)
            pv_clears = pv_state(pvpage)
            check(
                "saving after clearing removes providerLogo from local config and switches existing assistant avatars back to the generic icon",
                pv_clears["config"] == {"baseUrl": base_url, "model": "mock-model", "provider": "custom", "providerName": "像素工坊"}
                and "providerLogo" not in pv_clears["ls"]
                and pv_clears["empty"]["status"] == "当前配置：像素工坊（自定义品牌）"
                and len(pv_clears["assistant"]) == 1 and pv_clears["assistant"][0]["provider"] == "custom" and pv_clears["assistant"][0]["tone"] == "brand"
                and pv_clears["assistant"][0]["html"] == pv0s["preview"]["html"] and not pv_clears["assistant"][0]["img"],
                (pv_clears["config"], pv_clears["assistant"]),
            )

            pv_save("https://api.deepseek.com/v1", "deepseek-chat", "auto")
            pv_back = pv_state(pvpage)
            pvpage.locator("#cpSettingsBtn").click(); pvpage.wait_for_timeout(150)
            pv_back_s = pv_state(pvpage)
            check(
                "switching from a custom brand back to an auto-detected provider drops custom name/logo from config and hides the custom fields",
                pv_back["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "deepseek-chat"}
                and pv_back["empty"]["status"] == "当前配置：DeepSeek" and [c["agent"] for c in pv_back["cards"] if c["current"]] == ["deepseek"]
                and len(pv_back["assistant"]) == 1 and pv_back["assistant"][0]["provider"] == "deepseek" and "M23.748 4.482" in pv_back["assistant"][0]["html"]
                and "providerName" not in pv_back["ls"] and "providerLogo" not in pv_back["ls"]
                and pv_back_s["sel"] == "auto" and not pv_back_s["custom"]["visible"] and pv_back_s["custom"]["nameDisabled"]
                and pv_back_s["preview"]["provider"] == "deepseek" and pv_back_s["preview"]["tone"] == "light" and "M23.748 4.482" in pv_back_s["preview"]["html"],
                (pv_back["config"], pv_back["empty"]["status"], pv_back_s["sel"], pv_back_s["custom"]["visible"]),
            )

            pvpage.evaluate(
                """() => localStorage.setItem('mindcanvas.copilot.config', JSON.stringify({baseUrl: 'https://api.deepseek.com/v1', model: 'm-legacy', provider: 'custom', providerName: '<b>' + '很长'.repeat(20) + '</b>', providerLogo: '<svg onload="window.__y=1"><script>window.__z=1</script><circle cx="12" cy="12" r="9" fill="#ff0000"/></svg>'}))"""
            )
            pvpage.reload(wait_until="load"); pvpage.wait_for_timeout(800)
            open_panel(pvpage); pvpage.wait_for_timeout(300)
            pv_leg = pv_state(pvpage)
            exp_name = ("b" + "很长" * 20 + "/b")[:24]
            leg_logo = pv_leg["config"].get("providerLogo", "")
            leg_js = pvpage.evaluate("() => ({y: typeof window.__y !== 'undefined', z: typeof window.__z !== 'undefined'})")
            check(
                "legacy/hand-edited storage with a custom brand is re-sanitized on load (name clamped to 24 chars, logo scripts/events stripped, viewBox added) and rewritten canonically",
                pv_leg["config"] == {"baseUrl": "https://api.deepseek.com/v1", "model": "m-legacy", "provider": "custom", "providerName": exp_name, "providerLogo": leg_logo}
                and len(pv_leg["config"]["providerName"]) == 24 and pv_leg["config"]["providerName"] == exp_name
                and leg_logo.startswith("<svg") and 'viewBox="0 0 24 24"' in leg_logo and "<circle" in leg_logo and "#ff0000" in leg_logo
                and "onload" not in leg_logo.lower() and "<script" not in leg_logo.lower() and "window.__" not in leg_logo
                and not leg_js["y"] and not leg_js["z"]
                and pv_leg["empty"]["status"] == "当前配置：" + exp_name + "（自定义品牌）"
                and len(pv_leg["assistant"]) == 0 and pv_leg["header"]["brandMedia"] == 0,
                (pv_leg["config"], leg_js, pv_leg["empty"]["status"]),
            )
            pvctx.close()

            # ------------------------------------------------------------------
            # 2. Mobile widths: layout, touch open/close, no control overlap
            # ------------------------------------------------------------------
            print("\n== mobile responsive layout ==")
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, offline=True, is_mobile=True, has_touch=True)
            mpage = mctx.new_page()
            attach(mpage, "mobile")
            mpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            mpage.wait_for_timeout(750)
            m0 = mpage.evaluate(
                """() => {
                    const r = el => { const b = document.querySelector(el).getBoundingClientRect(); return {left:b.left,top:b.top,right:b.right,bottom:b.bottom,width:b.width,height:b.height}; };
                    const orb = document.querySelector('#copilotOrb');
                    return {orb: r('#copilotOrb'), orbCss: {w: orb.offsetWidth, h: orb.offsetHeight}, panelHidden: document.querySelector('#copilotPanel').hidden, scrollW: document.documentElement.scrollWidth, innerW: innerWidth,
                        layers: !!orb.querySelector('.cp-orb-wave-a') && !!orb.querySelector('.cp-orb-wave-b') && !!orb.querySelector('.cp-orb-wave-c') && !!orb.querySelector('.cp-orb-cloud') && !!orb.querySelector('.cp-orb-sheen') && !orb.querySelector('svg,[data-icon]'),
                        running: orb.getAnimations({subtree: true}).filter(a => a.playState === 'running').length};
                }"""
            )
            check("mobile Orb stays top-left and panel starts collapsed", not m0["panelHidden"] or (m0["orb"]["left"] <= 16 and m0["orb"]["top"] <= 16 and m0["orb"]["width"] <= 42 and m0["panelHidden"] and m0["scrollW"] <= m0["innerW"]), m0)
            check("mobile Orb keeps its 40px liquid layers and running animations", m0["orbCss"]["w"] == 40 and m0["orbCss"]["h"] == 40 and m0["layers"] and m0["running"] >= 9, m0)
            mpage.tap("#copilotOrb"); mpage.wait_for_timeout(380)
            mob = mpage.evaluate(
                """() => {
                    const r = el => { const b = document.querySelector(el).getBoundingClientRect(); return {left:b.left,top:b.top,right:b.right,bottom:b.bottom,width:b.width,height:b.height}; };
                    const send = document.querySelector('#cpSend'), close = document.querySelector('#cpCloseBtn'), settings = document.querySelector('#cpSettingsBtn');
                    return {orb: r('#copilotOrb'), panel: r('#copilotPanel'), toolbar: r('#toolbar'), zoombar: r('#zoombar'), input: r('#cpInput'), send: r('#cpSend'), close: r('#cpCloseBtn'),
                        emptyVis: !document.querySelector('#cpEmpty').hidden && !!document.querySelector('#cpEmpty').offsetHeight,
                        settingsVis: !!settings.offsetWidth, closeVis: !!close.offsetWidth, sendVis: !!send.offsetWidth, stopHidden: document.querySelector('#cpStop').hidden,
                        w: innerWidth, h: innerHeight, scrollW: document.documentElement.scrollWidth};
                }"""
            )
            check("mobile panel fits viewport and opens below Orb/toolbar", not mpage.locator("#copilotPanel").is_hidden() and mob["panel"]["left"] >= 0 and mob["panel"]["right"] <= mob["w"] and mob["panel"]["bottom"] <= mob["h"] and mob["panel"]["top"] >= mob["orb"]["bottom"] - 0.5 and mob["panel"]["top"] >= mob["toolbar"]["bottom"] - 0.5, mob)
            check("mobile Orb does not cover toolbar controls", mob["orb"]["right"] <= mob["toolbar"]["left"] + 0.5 and mob["panel"]["bottom"] <= mob["zoombar"]["top"], mob)
            check("mobile composer and header controls remain usable", mob["emptyVis"] and mob["settingsVis"] and mob["closeVis"] and mob["sendVis"] and mob["stopHidden"] and mob["send"]["width"] >= 40 and mob["send"]["height"] >= 40 and mob["close"]["width"] >= 32 and mob["input"]["width"] >= 220 and mob["scrollW"] <= mob["w"], mob)
            mob_cards = mpage.evaluate(
                """() => {
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left,top:b.top,right:b.right,bottom:b.bottom,width:b.width,height:b.height}; };
                    const panel = r(document.querySelector('#copilotPanel')), deck = r(document.querySelector('#cpAiDeck')), hint = r(document.querySelector('#cpAiHint'));
                    const cards = [...document.querySelectorAll('#cpAiDeck .cp-ai-card')].map(c => ({agent: c.dataset.agent, ...r(c), svg: !!c.querySelector('.cp-ai-logo svg')}));
                    const header = document.querySelector('.cp-head .cp-brand');
                    return {panel, deck, hint, cards, headerHasAvatar: !!document.querySelector('.cp-head .cp-brand-orb,.cp-head .cp-brand svg,.cp-head .cp-brand img'), scrollW: document.documentElement.scrollWidth, innerW: innerWidth};
                }"""
            )
            check(
                "mobile empty state shows the six-card fan without avatar in header, clipped cards or horizontal overflow",
                mob_cards["headerHasAvatar"] is False and len(mob_cards["cards"]) == 6 and all(c["svg"] and c["width"] >= 70 for c in mob_cards["cards"])
                and all(c["left"] >= mob_cards["panel"]["left"] and c["right"] <= mob_cards["panel"]["right"] for c in mob_cards["cards"])
                and mob_cards["deck"]["bottom"] <= mob_cards["panel"]["bottom"] and mob_cards["hint"]["left"] >= mob_cards["panel"]["left"] and mob_cards["hint"]["right"] <= mob_cards["panel"]["right"]
                and mob_cards["scrollW"] <= mob_cards["innerW"],
                mob_cards,
            )
            mpage.wait_for_timeout(560)
            mpage.screenshot(path=str(ART / "copilot-mobile.png"))
            mpage.tap("#cpEmptySettings"); mpage.wait_for_timeout(300)
            mset = mpage.evaluate(
                """() => {
                    const p = document.querySelector('#copilotPanel').getBoundingClientRect(), b = document.querySelector('#cpBaseUrl').getBoundingClientRect();
                    const sel = document.querySelector('#cpProviderSelect').getBoundingClientRect(), prev = document.querySelector('#cpProviderPreview').getBoundingClientRect();
                    const hint = document.querySelector('#cpProviderHint').getBoundingClientRect(), view = document.querySelector('#cpSettingsView');
                    return {settingsVis: !document.querySelector('#cpSettingsView').hidden, baseInPanel: b.left >= p.left && b.right <= p.right && b.top >= p.top && b.bottom <= p.bottom,
                        selInPanel: sel.width >= 160 && sel.height >= 32 && sel.left >= p.left && sel.right <= p.right && prev.width == 30 && prev.height == 30 && prev.left >= sel.right - 1 && prev.right <= p.right && prev.top >= sel.top - 1 && prev.bottom <= sel.bottom + 1,
                        hintInPanel: hint.width > 0 && hint.left >= p.left && hint.right <= p.right && document.querySelector('#cpProviderHint').textContent.trim().length > 0,
                        selScroll: view.scrollWidth <= view.clientWidth + 1, w: innerWidth, h: innerHeight};
                }"""
            )
            check("mobile settings view stays inside the panel", mset["settingsVis"] and mset["baseInPanel"], mset)
            check("mobile provider selector, preview badge and hint fit inside the settings panel without horizontal overflow", mset["selInPanel"] and mset["hintInPanel"] and mset["selScroll"], mset)
            mpage.locator("#cpProviderSelect").select_option("custom"); mpage.wait_for_timeout(150)
            mpage.locator("#cpCustomName").fill("我的移动品牌"); mpage.wait_for_timeout(120)
            mcustom = mpage.evaluate(
                """() => {
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left,top:b.top,right:b.right,bottom:b.bottom,width:b.width,height:b.height}; };
                    const q = s => document.querySelector(s);
                    const panel = r(q('#copilotPanel')), view = q('#cpSettingsView');
                    const fields = q('#cpCustomFields'), name = q('#cpCustomName'), pick = q('#cpCustomLogoPick'), prev = q('#cpProviderPreview');
                    return {visible: !fields.hidden && fields.offsetHeight > 0, panel, fields: r(fields), name: r(name), pick: r(pick),
                        prev: {provider: prev.dataset.provider || '', tone: prev.dataset.tone || '', w: prev.getBoundingClientRect().width, h: prev.getBoundingClientRect().height},
                        hint: q('#cpProviderHint').textContent.trim(), scrollW: view.scrollWidth, clientW: view.clientWidth,
                        docW: document.documentElement.scrollWidth, innerW: innerWidth,
                        nameOverflow: name.scrollWidth > name.clientWidth + 1};
                }"""
            )
            inside = lambda b: b["left"] >= mcustom["panel"]["left"] - 0.5 and b["right"] <= mcustom["panel"]["right"] + 0.5 and b["width"] > 0 and b["height"] > 0
            check(
                "on mobile, choosing a custom brand reveals name and logo controls that stay inside the settings panel with a generic AI preview and no horizontal overflow",
                mcustom["visible"] and inside(mcustom["fields"]) and inside(mcustom["name"]) and inside(mcustom["pick"])
                and mcustom["name"]["height"] >= 32 and mcustom["pick"]["width"] >= 44 and mcustom["pick"]["height"] >= 32
                and not mcustom["nameOverflow"]
                and mcustom["prev"]["provider"] == "custom" and mcustom["prev"]["tone"] == "brand"
                and abs(mcustom["prev"]["w"] - 30) < 0.6 and abs(mcustom["prev"]["h"] - 30) < 0.6
                and "我的移动品牌" in mcustom["hint"] and "自定义品牌" in mcustom["hint"]
                and mcustom["scrollW"] <= mcustom["clientW"] + 1 and mcustom["docW"] <= mcustom["innerW"],
                mcustom,
            )
            mpage.locator("#cpCustomLogoPick").scroll_into_view_if_needed(); mpage.wait_for_timeout(160)
            mpage.screenshot(path=str(ART / "copilot-mobile-custom.png"))
            mpage.tap("#cpSettingsCancel"); mpage.wait_for_timeout(180)
            mpage.tap("#cpCloseBtn"); mpage.wait_for_timeout(180)
            check("mobile tap closes the panel", mpage.locator("#copilotPanel").is_hidden() and mpage.locator("#copilotOrb").get_attribute("aria-expanded") == "false")
            mctx.close()

            sctx = browser.new_context(viewport={"width": 320, "height": 700}, offline=True, is_mobile=True, has_touch=True)
            spage = sctx.new_page()
            attach(spage, "mobile-320")
            spage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            spage.wait_for_timeout(700)
            spage.tap("#copilotOrb"); spage.wait_for_timeout(350)
            small = spage.evaluate(
                """() => {
                    const r = el => { const b = document.querySelector(el).getBoundingClientRect(); return {left:b.left,top:b.top,right:b.right,bottom:b.bottom,width:b.width,height:b.height}; };
                    const orb = document.querySelector('#copilotOrb');
                    return {orb: r('#copilotOrb'), orbCss: {w: orb.offsetWidth, h: orb.offsetHeight}, panel: r('#copilotPanel'), toolbar: r('#toolbar'), zoombar: r('#zoombar'), w: innerWidth, h: innerHeight};
                }"""
            )
            check("320px layout keeps 36px Orb, toolbar, panel and zoom bar from overlapping", small["orbCss"]["w"] == 36 and small["orbCss"]["h"] == 36 and small["orb"]["right"] <= small["toolbar"]["left"] + 0.5 and small["panel"]["top"] >= small["toolbar"]["bottom"] - 0.5 and small["panel"]["bottom"] <= small["zoombar"]["top"] - 4 and small["panel"]["left"] >= 0 and small["panel"]["right"] <= small["w"] and small["panel"]["bottom"] <= small["h"], small)
            small_cards = spage.evaluate(
                """() => {
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left,top:b.top,right:b.right,bottom:b.bottom,width:b.width,height:b.height}; };
                    const panel = r(document.querySelector('#copilotPanel')), msgs = r(document.querySelector('#cpMessages')), empty = r(document.querySelector('#cpEmpty'));
                    const cards = [...document.querySelectorAll('#cpAiDeck .cp-ai-card')].map(c => ({agent: c.dataset.agent, ...r(c), svg: !!c.querySelector('.cp-ai-logo svg'), name: c.querySelector('.cp-ai-name').textContent.trim()}));
                    const msg = document.querySelector('#cpMessages');
                    return {panel, msgs, empty, cards, names: cards.map(c => c.name), scrollW: document.documentElement.scrollWidth, innerW: innerWidth,
                        msgOverflowX: msg.scrollWidth <= msg.clientWidth + 1, emptyVis: !!document.querySelector('#cpEmpty').offsetHeight, fitsMsg: empty.top >= msgs.top - 1 && empty.bottom <= msgs.bottom + 1};
                }"""
            )
            check(
                "320px viewport keeps all six cards, names and hint inside the empty state and messages area without clipping or overflow",
                len(small_cards["cards"]) == 6 and small_cards["names"] == ["ChatGPT", "Claude", "Gemini", "DeepSeek", "Kimi", "通义千问"]
                and all(c["svg"] and c["width"] >= 60 for c in small_cards["cards"])
                and all(c["left"] >= small_cards["panel"]["left"] and c["right"] <= small_cards["panel"]["right"] for c in small_cards["cards"])
                and small_cards["emptyVis"] and small_cards["fitsMsg"] and small_cards["msgOverflowX"] and small_cards["scrollW"] <= small_cards["innerW"],
                small_cards,
            )
            spage.wait_for_timeout(560)
            spage.screenshot(path=str(ART / "copilot-mobile-320.png"))
            sctx.close()

            # ------------------------------------------------------------------
            # 3. Local mock API: SSE chat, loading/stop, error paths, CORS, leaks
            # ------------------------------------------------------------------
            print("\n== local mock API: SSE chat, stop, errors, CORS ==")
            actx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=False)
            apage = actx.new_page()
            attach(apage, "api")
            apage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            apage.wait_for_timeout(800)
            configure(apage, base_url, SECRET, "mock-model")
            check("saving local API settings marks model online", apage.locator("#cpModelLabel").inner_text().strip() == "mock-model" and "online" in (apage.locator("#cpModelLabel").get_attribute("class") or ""))
            idle0 = orb_info(apage)
            check("Liquid Orb starts API chat idle with breathing animation and no status", idle0["state"] == "idle" and "cpBreath" in idle0["anim"] and idle0["status"] == "", idle0)

            # First turn: split-byte CRLF SSE, multi-line data, comment, [DONE].
            send(apage, "第一轮问题")
            first = wait_last_assistant(apage, lambda m: m["bubble"].strip() == "你好，世界" and not m["meta"] and not m["error"], "first SSE assistant reply", timeout=10)
            wait_idle(apage)
            first_msgs = messages(apage)
            check("basic chat renders user message and streamed assistant reply", len(first_msgs) == 2 and first_msgs[0]["role"] == "user" and first_msgs[0]["bubble"].strip() == "第一轮问题" and first_msgs[1]["bubble"].strip() == "你好，世界" and not first_msgs[1]["error"] and not first_msgs[1]["typing"], first_msgs)
            check("composer resets after reply: input empty, stop hidden", apage.locator("#cpInput").input_value() == "" and apage.locator("#cpStop").is_hidden() and apage.locator("#cpMessages").get_attribute("aria-busy") == "false", apage.locator("#cpInput").input_value())

            req1 = post_requests()[-1]
            body1 = req1["body"] or {}
            check("request targets Chat Completions with Bearer key and JSON body", req1["path"] == "/v1/chat/completions" and req1["authorization"] == "Bearer " + SECRET and req1["content_type"].lower().startswith("application/json") and body1.get("model") == "mock-model" and body1.get("stream") is True, {"path": req1["path"], "ct": req1["content_type"], "body": body1})
            msgs1 = body1.get("messages") or []
            sys1 = (msgs1[0].get("content", "") if msgs1 and isinstance(msgs1[0], dict) and msgs1[0].get("role") == "system" else "")
            check("request sends one system context plus the first user turn and no key in body", len(msgs1) == 2 and msgs1[0].get("role") == "system" and "[知识上下文]" in sys1 and "模式：全知识库" in sys1 and "id=s1" in sys1 and msgs1[1] == {"role": "user", "content": "第一轮问题"} and sys1.count("[知识上下文]") == 1 and SECRET not in json.dumps(body1, ensure_ascii=False), (msgs1[:1], msgs1[1:]))

            # Second turn sends conversation history.
            send(apage, "第二轮")
            poll(lambda: len([m for m in messages(apage) if m["role"] == "assistant"]), lambda n: n >= 2, "second assistant turn", timeout=10)
            wait_last_assistant(apage, lambda m: m["bubble"].strip() == "你好，世界" and not m["error"] and not m["meta"], "second SSE reply", timeout=10)
            wait_idle(apage)
            req2 = post_requests()[-1]
            msgs2 = (req2["body"] or {}).get("messages") or []
            sys2 = (msgs2[0].get("content", "") if msgs2 and isinstance(msgs2[0], dict) and msgs2[0].get("role") == "system" else "")
            check("second request carries one fresh system context plus prior user/assistant history", len(msgs2) == 4 and msgs2[0].get("role") == "system" and "模式：全知识库" in sys2 and sys2.count("[知识上下文]") == 1 and all("[知识上下文]" not in m.get("content", "") for m in msgs2[1:]) and msgs2[1:] == [
                {"role": "user", "content": "第一轮问题"},
                {"role": "assistant", "content": "你好，世界"},
                {"role": "user", "content": "第二轮"},
            ], msgs2)

            # Loading state (typing dots + stop button) while waiting for first byte.
            send(apage, "WAITLOAD 加载状态")
            loading = wait_last_assistant(apage, lambda m: m["typing"], "typing dots while waiting", timeout=3)
            load_dom = apage.evaluate("() => ({stopVisible: !document.querySelector('#cpStop').hidden, sendDisabled: document.querySelector('#cpSend').disabled, busy: document.querySelector('#cpMessages').getAttribute('aria-busy'), dots: document.querySelectorAll('#cpMessages .cp-typing i').length})")
            check("loading state shows typing dots and visible stop control", loading["typing"] and load_dom["stopVisible"] and load_dom["sendDisabled"] and load_dom["busy"] == "true" and load_dom["dots"] == 3, load_dom)
            think_orb = orb_info(apage)
            check("waiting for first byte drives Liquid Orb thinking state and live status", think_orb["state"] == "thinking" and "cpOrbThink" in think_orb["anim"] and "cpOrbHalo" in think_orb["haloAnim"] and think_orb["status"] == "正在思考" and think_orb["expanded"] == "true", think_orb)
            apage.screenshot(path=str(ART / "copilot-thinking.png"))
            wait_last_assistant(apage, lambda m: m["bubble"].strip() == "你好，世界" and not m["typing"] and not m["error"], "WAITLOAD reply", timeout=10)
            wait_idle(apage)
            check("loading state resolves to the streamed reply", messages(apage)[-1]["bubble"].strip() == "你好，世界")
            ready_orb = orb_info(apage)
            check("Liquid Orb returns to idle after completed streamed reply", ready_orb["state"] == "idle" and "cpBreath" in ready_orb["anim"] and ready_orb["status"] == "", ready_orb)
            apage.screenshot(path=str(ART / "copilot-chat.png"))

            # Reasoning stream: reasoning_content arrives first without becoming a visible answer.
            posts_before_reason = len(post_requests())
            send(apage, "REASONING 推理状态")
            poll(lambda: len(post_requests()), lambda n: n > posts_before_reason, "reasoning request", timeout=4)
            apage.wait_for_timeout(90)
            reasoning_mid = apage.evaluate(
                """() => {
                    const ms = [...document.querySelectorAll('#cpMessages .cp-msg')], last = ms[ms.length - 1];
                    const o = document.querySelector('#copilotOrb'), c = getComputedStyle(o.querySelector('.cp-orb-core')), h = getComputedStyle(o.querySelector('.cp-orb-halo'));
                    return {bubble: last?.querySelector('.cp-bubble')?.innerText || '', typing: !!last?.querySelector('.cp-typing'),
                        state: o.dataset.state, anim: c.animationName, haloAnim: h.animationName,
                        status: document.querySelector('#cpOrbStatus')?.textContent || '', allText: document.querySelector('#cpMessages').innerText};
                }"""
            )
            check("reasoning_content keeps Orb thinking and is never rendered in the transcript", reasoning_mid["state"] == "thinking" and "cpOrbThink" in reasoning_mid["anim"] and reasoning_mid["typing"] and reasoning_mid["bubble"] == "" and "仅用于验证的推理内容" not in reasoning_mid["allText"], reasoning_mid)

            def streaming_state(page):
                return page.evaluate(
                    """() => {
                        const ms = [...document.querySelectorAll('#cpMessages .cp-msg')], last = ms[ms.length - 1];
                        const o = document.querySelector('#copilotOrb'), c = getComputedStyle(o.querySelector('.cp-orb-core')), h = getComputedStyle(o.querySelector('.cp-orb-halo'));
                        return {bubble: last?.querySelector('.cp-bubble')?.innerText || '', meta: last?.querySelector('.cp-msg-meta')?.innerText || '',
                            state: o.dataset.state, anim: c.animationName, haloAnim: h.animationName,
                            status: document.querySelector('#cpOrbStatus')?.textContent || '', allText: document.querySelector('#cpMessages').innerText};
                    }"""
                )

            generating = poll(lambda: streaming_state(apage), lambda s: s["state"] == "generating" and "思考后的" in s["bubble"] and "回答" not in s["bubble"], "Orb generating and first visible chunk", timeout=4, interval=0.04)
            check("first visible content switches Liquid Orb to generating state", "cpOrbGenerate" in generating["anim"] and "cpOrbHalo" in generating["haloAnim"] and generating["status"] == "正在生成回答" and "仅用于验证的推理内容" not in generating["allText"], generating)
            wait_last_assistant(apage, lambda m: m["bubble"].strip() == "思考后的回答" and not m["typing"] and not m["error"] and not m["meta"], "REASONING reply", timeout=8)
            wait_idle(apage)
            after_reason = streaming_state(apage)
            check("reasoning stream resolves to visible content only with Orb back to idle", after_reason["bubble"].strip() == "思考后的回答" and after_reason["state"] == "idle" and after_reason["status"] == "" and "仅用于验证的推理内容" not in after_reason["allText"], after_reason)

            # Stop generation keeps partial content and marks it stopped.
            send(apage, "SLOW 慢一点")
            wait_last_assistant(apage, lambda m: "正在思考" in m["bubble"], "partial slow reply", timeout=4)
            stop_ready = apage.evaluate("() => ({stopVisible: !document.querySelector('#cpStop').hidden, sendDisabled: document.querySelector('#cpSend').disabled})")
            check("stop button appears while streaming", stop_ready["stopVisible"] and stop_ready["sendDisabled"], stop_ready)
            slow_orb = orb_info(apage)
            check("streaming partial reply shows Liquid Orb generating state", slow_orb["state"] == "generating" and "cpOrbGenerate" in slow_orb["anim"] and slow_orb["status"] == "正在生成回答", slow_orb)
            apage.locator("#cpStop").click()
            wait_idle(apage, timeout=4)
            stopped = wait_last_assistant(apage, lambda m: "已停止生成" in m["meta"], "stopped state", timeout=4)
            check("stopping generation keeps partial text without error styling", "正在思考" in stopped["bubble"] and not stopped["error"] and not stopped["typing"], stopped)
            stop_focus = apage.evaluate("() => ({id: document.activeElement ? document.activeElement.id : '', tag: document.activeElement ? document.activeElement.tagName : ''})")
            check("stopping generation restores keyboard focus to the desktop composer", stop_focus["id"] == "cpInput", stop_focus)
            stop_orb = orb_info(apage)
            check("user stop returns Liquid Orb to idle instead of error", stop_orb["state"] == "idle" and "cpBreath" in stop_orb["anim"] and stop_orb["status"] == "", stop_orb)

            # Recovery after stop: stopped assistant is excluded from future history.
            send(apage, "恢复对话")
            poll(lambda: len([m for m in messages(apage) if m["role"] == "assistant"]), lambda n: n >= 6, "assistant reply after stop", timeout=10)
            wait_last_assistant(apage, lambda m: m["bubble"].strip() == "你好，世界" and not m["error"] and not m["meta"], "recovery reply", timeout=10)
            wait_idle(apage)
            hist_recovery = (post_requests()[-1]["body"] or {}).get("messages", [])
            check("history after stop excludes stopped assistant but recovers cleanly", hist_recovery[-1] == {"role": "user", "content": "恢复对话"} and all(m["content"] not in ("正在思考", "已停止生成") for m in hist_recovery) and len([m for m in hist_recovery if m["role"] == "assistant"]) == 4 and {"role": "assistant", "content": "思考后的回答"} in hist_recovery and all("仅用于验证的推理内容" not in m["content"] for m in hist_recovery), hist_recovery)

            # Non-SSE JSON response is rejected.
            m_json = send_and_expect_error(apage, "JSON 返回")
            json_orb = orb_info(apage)
            check("non-SSE JSON response is rejected instead of treated as success", "SSE" in m_json["meta"] and "Content-Type" in m_json["meta"] and m_json["bubble"].strip() == "请求失败" and "not stream" not in json.dumps(messages(apage), ensure_ascii=False), m_json)
            err_alert = apage.evaluate(
                """() => {
                    const row = document.querySelector('#cpMessages .cp-msg:last-child');
                    const meta = row.querySelector('.cp-msg-meta'), bubble = row.querySelector('.cp-bubble');
                    return {error: row.classList.contains('error'), role: meta.getAttribute('role'), hidden: meta.hidden,
                        rich: bubble.classList.contains('rich'), bubble: bubble.innerText, meta: meta.innerText};
                }"""
            )
            check("error replies render as an alert card while the failure bubble stays plain text", err_alert["error"] and err_alert["role"] == "alert" and (not err_alert["hidden"]) and (not err_alert["rich"]) and err_alert["bubble"].strip() == "请求失败" and "SSE" in err_alert["meta"] and "Content-Type" in err_alert["meta"], err_alert)
            check("failure turns Liquid Orb to error state with red aura and live status", json_orb["state"] == "error" and "cpOrbError" in json_orb["anim"] and "cpOrbHalo" in json_orb["haloAnim"] and json_orb["status"] == "请求异常" and "251, 113, 133" in json_orb["haloBg"], json_orb)

            # EOF before [DONE].
            m_nodone = send_and_expect_error(apage, "NODONE 断流")
            check("stream ending before [DONE] reports interruption and keeps partial text", "DONE" in m_nodone["meta"] and "中断" in m_nodone["meta"] and "半截答案" in m_nodone["bubble"] and orb_info(apage)["state"] == "error", m_nodone)

            # SSE error object.
            m_sseerr = send_and_expect_error(apage, "SSEERROR 服务端错误")
            check("SSE error payload is surfaced as an error", "服务端错误" in m_sseerr["meta"] and "upstream exploded" in m_sseerr["meta"] and m_sseerr["bubble"].strip() == "请求失败" and orb_info(apage)["state"] == "error", m_sseerr)

            # Malformed SSE JSON.
            m_bad = send_and_expect_error(apage, "BADJSON 坏数据")
            check("malformed SSE data is rejected", "SSE 数据格式异常" in m_bad["meta"] and m_bad["bubble"].strip() == "请求失败" and orb_info(apage)["state"] == "error", m_bad)

            # Empty stream.
            m_empty = send_and_expect_error(apage, "EMPTY 空响应")
            check("empty streamed response is reported", "空响应" in m_empty["meta"] and m_empty["bubble"].strip() == "请求失败" and orb_info(apage)["state"] == "error", m_empty)

            # HTTP error echoes the key: UI must redact it.
            m_http = send_and_expect_error(apage, "HTTPERROR 鉴权")
            http_orb = orb_info(apage)
            check("HTTP 401 is classified as auth failure and redacts echoed API key", "鉴权失败" in m_http["meta"] and "HTTP 401" in m_http["meta"] and "[已隐藏]" in m_http["meta"] and SECRET not in m_http["meta"] and SECRET not in m_http["bubble"] and m_http["bubble"].strip() == "请求失败" and http_orb["state"] == "error", m_http)

            m_model = send_and_expect_error(apage, "MODELERROR 模型")
            model_orb = orb_info(apage)
            check("HTTP 400 model error is classified with supported-model detail", "模型不可用" in m_model["meta"] and "HTTP 400" in m_model["meta"] and "deepseek-flash" in m_model["meta"] and "deepseek-v4-pro" in m_model["meta"] and m_model["bubble"].strip() == "请求失败" and model_orb["state"] == "error", m_model)
            apage.screenshot(path=str(ART / "copilot-error.png"))

            m_404 = send_and_expect_error(apage, "ENDPOINT404 地址")
            orb_404 = orb_info(apage)
            check("HTTP 404 is classified as an endpoint error with DeepSeek API guidance", "接口地址错误" in m_404["meta"] and "HTTP 404" in m_404["meta"] and "api.deepseek.com" in m_404["meta"] and orb_404["state"] == "error", m_404)

            m_429 = send_and_expect_error(apage, "RATELIMIT 限流")
            orb_429 = orb_info(apage)
            check("HTTP 429 is classified as rate/quota limiting", "请求受限" in m_429["meta"] and "HTTP 429" in m_429["meta"] and orb_429["state"] == "error", m_429)

            m_502 = send_and_expect_error(apage, "UPSTREAM502 上游")
            orb_502 = orb_info(apage)
            check("HTTP 5xx is classified as an upstream service error", "上游服务错误" in m_502["meta"] and "HTTP 502" in m_502["meta"] and orb_502["state"] == "error", m_502)

            # Normal request after errors: error turns are not sent as assistant content.
            before_recover_n = len(messages(apage))
            send(apage, "错误后恢复")
            poll(lambda: len(messages(apage)), lambda n: n >= before_recover_n + 2, "post-error turn", timeout=10)
            wait_last_assistant(apage, lambda m: m["bubble"].strip() == "你好，世界" and not m["error"] and not m["meta"], "reply after errors", timeout=10)
            wait_idle(apage)
            hist_err = (post_requests()[-1]["body"] or {}).get("messages", [])
            check("error turns do not poison later chat history or composer state", hist_err[-1] == {"role": "user", "content": "错误后恢复"} and all(m["content"] not in ("请求失败", "not stream", "半截答案") for m in hist_err) and apage.locator("#cpStop").is_hidden(), hist_err)
            recovered_orb = orb_info(apage)
            check("successful reply clears Liquid Orb error back to idle", recovered_orb["state"] == "idle" and "cpBreath" in recovered_orb["anim"] and recovered_orb["status"] == "" and recovered_orb["haloAnim"] == "cpOrbHalo", recovered_orb)

            # Full /chat/completions Base URL: request path must not be duplicated.
            configure(apage, base_url + "/chat/completions/", SECRET, "mock-model")
            endpoint_cfg = apage.evaluate("() => JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}')")
            before_ep_n = len(messages(apage))
            send(apage, "完整端点测试")
            poll(lambda: len(messages(apage)), lambda n: n >= before_ep_n + 2, "full endpoint turn", timeout=10)
            wait_last_assistant(apage, lambda m: m["bubble"].strip() == "你好，世界" and not m["error"] and not m["meta"], "full endpoint reply", timeout=10)
            wait_idle(apage)
            ep_req = post_requests()[-1]
            check("full /chat/completions Base URL is called as-is without duplicating the path", endpoint_cfg == {"baseUrl": base_url + "/chat/completions", "model": "mock-model"} and ep_req["path"] == "/v1/chat/completions" and messages(apage)[-1]["bubble"].strip() == "你好，世界", {"config": endpoint_cfg, "path": ep_req["path"]})

            # Rich Markdown stream: safe text-only rendering of blocks and inline styles.
            before_md = len(messages(apage))
            send(apage, "MARKDOWN 排版测试")
            poll(lambda: len(messages(apage)), lambda n: n >= before_md + 2, "markdown turn", timeout=10)
            wait_last_assistant(apage, lambda m: "普通文本" in m["bubble"] and not m["error"], "markdown reply", timeout=10)
            wait_idle(apage)
            apage.wait_for_timeout(60)
            md_dom = apage.evaluate(
                """() => {
                    const rows = [...document.querySelectorAll('#cpMessages .cp-msg')], row = rows[rows.length - 1];
                    const b = row.querySelector('.cp-bubble'), meta = row.querySelector('.cp-msg-meta');
                    const pre = b.querySelector('pre.cp-md-pre'), code = b.querySelector('code.cp-md-code');
                    const inv = b.querySelector('.cp-cite-invalid'), msgs = document.querySelector('#cpMessages');
                    const panelR = document.querySelector('#copilotPanel').getBoundingClientRect();
                    const rowR = row.getBoundingClientRect(), bubbleR = b.getBoundingClientRect();
                    const preR = pre ? pre.getBoundingClientRect() : null, invR = inv ? inv.getBoundingClientRect() : null;
                    return {
                        error: row.classList.contains('error'), rich: b.classList.contains('rich'),
                        metaRole: meta.getAttribute('role'),
                        bubbleFits: bubbleR.left >= panelR.left - 0.5 && bubbleR.right <= panelR.right + 0.5 && bubbleR.right <= rowR.right + 0.5,
                        preFits: !!preR && preR.left >= bubbleR.left - 0.5 && preR.right <= bubbleR.right + 0.5,
                        preScroll: !!pre && pre.scrollWidth > pre.clientWidth,
                        invalidFits: !!invR && invR.left >= bubbleR.left - 0.5 && invR.right <= bubbleR.right + 0.5,
                        rowOverflowX: row.scrollWidth <= row.clientWidth + 1,
                        msgsOverflowX: msgs.scrollWidth <= msgs.clientWidth + 1,
                        docFits: document.documentElement.scrollWidth <= innerWidth + 1,
                        h1: b.querySelector('h1') ? b.querySelector('h1').textContent : '',
                        strong: b.querySelectorAll('strong.cp-md-strong').length,
                        em: b.querySelectorAll('em.cp-md-em').length,
                        bTags: b.querySelectorAll('b').length,
                        inlineCode: code ? code.textContent : '',
                        preLang: pre ? (pre.dataset.lang || '') : '',
                        preText: pre ? pre.textContent : '',
                        quote: b.querySelector('blockquote') ? b.querySelector('blockquote').textContent : '',
                        listItems: b.querySelectorAll('ul.cp-md-list li').length,
                        citeIds: [...b.querySelectorAll('.cp-cite')].map(x => x.dataset.nodeId),
                        citesInCode: b.querySelectorAll('code .cp-cite, code .cp-cite-invalid, pre .cp-cite, pre .cp-cite-invalid').length,
                        media: b.querySelectorAll('img,script').length,
                        text: b.textContent, xss: window.__xss ?? null,
                    };
                }"""
            )
            check(
                "streamed Markdown renders headings, emphasis, inline code, lists, quotes and fenced code",
                (not md_dom["error"]) and md_dom["rich"] and md_dom["metaRole"] == "status" and md_dom["h1"] == "标题一" and md_dom["strong"] == 1 and md_dom["em"] == 1 and md_dom["bTags"] == 0
                and md_dom["inlineCode"] == "[[s1]] <b>code</b>" and md_dom["preLang"] == "python"
                and "[[s1]]" in md_dom["preText"] and "window.__xss=2" in md_dom["preText"] and md_dom["listItems"] == 2
                and "window.__xss=1" in md_dom["quote"], md_dom,
            )
            check(
                "Markdown rendering injects no HTML/script and leaves citations inside code literal",
                md_dom["media"] == 0 and md_dom["xss"] is None and md_dom["citesInCode"] == 0 and "<b>code</b>" in md_dom["text"]
                and '<img src=x onerror="window.__xss=1">' in md_dom["text"] and "<script>window.__xss=3</script>" in md_dom["text"]
                and md_dom["citeIds"] == ["s1", "s1"], (md_dom["media"], md_dom["xss"], md_dom["citesInCode"], md_dom["citeIds"]),
            )
            check(
                "Markdown bubbles stay inside the panel; long code scrolls inside the pre and long invalid citations wrap instead of clipping",
                md_dom["bubbleFits"] and md_dom["preFits"] and md_dom["preScroll"] and md_dom["invalidFits"]
                and md_dom["rowOverflowX"] and md_dom["msgsOverflowX"] and md_dom["docFits"],
                {k: md_dom[k] for k in ("bubbleFits", "preFits", "preScroll", "invalidFits", "rowOverflowX", "msgsOverflowX", "docFits")},
            )

            # Smart auto-scroll: follow the bottom only while the user stays there.
            before_scroll = len(messages(apage))
            send(apage, "SCROLL 底部跟随")
            poll(lambda: "滚动行 1" in (last_assistant_state(apage) or {}).get("bubble", ""), bool, "first scroll chunk at bottom", timeout=5)
            poll(lambda: len(messages(apage)), lambda n: n >= before_scroll + 2, "scroll turn", timeout=10)
            wait_last_assistant(apage, lambda m: "末尾内容" in m["bubble"] and not m["error"], "scroll reply", timeout=10)
            wait_idle(apage)
            apage.wait_for_timeout(80)
            scroll_bottom = apage.evaluate("() => { const m = document.querySelector('#cpMessages'); return {top: m.scrollTop, max: m.scrollHeight - m.clientHeight, gap: m.scrollHeight - m.scrollTop - m.clientHeight}; }")
            check("streamed reply stays pinned to the bottom while the transcript was at the bottom", scroll_bottom["max"] > 120 and scroll_bottom["gap"] <= 2, scroll_bottom)

            before_scroll2 = len(messages(apage))
            send(apage, "SCROLL 用户上翻")
            poll(lambda: "滚动行 1" in (last_assistant_state(apage) or {}).get("bubble", ""), bool, "first scroll chunk before scroll-up", timeout=5)
            apage.evaluate("() => { document.querySelector('#cpMessages').scrollTop = 0; }")
            apage.wait_for_timeout(180)
            scroll_mid = apage.evaluate("() => document.querySelector('#cpMessages').scrollTop")
            poll(lambda: len(messages(apage)), lambda n: n >= before_scroll2 + 2, "scroll-up turn", timeout=10)
            wait_last_assistant(apage, lambda m: "末尾内容" in m["bubble"] and not m["error"], "scroll-up reply", timeout=10)
            wait_idle(apage)
            apage.wait_for_timeout(80)
            scroll_up = apage.evaluate("() => { const m = document.querySelector('#cpMessages'); return {top: m.scrollTop, max: m.scrollHeight - m.clientHeight}; }")
            check("scrolling up during streaming keeps the viewport in place through completion", scroll_mid <= 2 and scroll_up["top"] <= 2 and scroll_up["max"] > 120, (scroll_mid, scroll_up))

            # Rich Markdown on mobile: the same long code/citation reply must
            # fit inside the 390x844 bottom-sheet panel and scroll horizontally
            # only inside the fenced code block.
            mmctx = browser.new_context(viewport={"width": 390, "height": 844}, offline=False, is_mobile=True, has_touch=True)
            mmpage = mmctx.new_page()
            attach(mmpage, "api-mobile-markdown")
            mmpage.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            mmpage.wait_for_timeout(650)
            configure(mmpage, base_url, SECRET, "mock-model")
            send(mmpage, "MARKDOWN 移动端排版测试")
            poll(lambda: len(messages(mmpage)), lambda n: n >= 2, "mobile markdown turn", timeout=10)
            wait_last_assistant(mmpage, lambda m: "普通文本" in m["bubble"] and not m["error"], "mobile markdown reply", timeout=10)
            wait_idle(mmpage)
            mmpage.wait_for_timeout(80)
            mm_geo = mmpage.evaluate(
                """() => {
                    const rows = [...document.querySelectorAll('#cpMessages .cp-msg')], row = rows[rows.length - 1];
                    const b = row.querySelector('.cp-bubble'), body = row.querySelector('.cp-msg-body'), msgs = document.querySelector('#cpMessages');
                    const pre = b.querySelector('pre.cp-md-pre'), inv = b.querySelector('.cp-cite-invalid');
                    const panelR = document.querySelector('#copilotPanel').getBoundingClientRect();
                    const rowR = row.getBoundingClientRect(), bodyR = body.getBoundingClientRect();
                    const br = b.getBoundingClientRect(), preR = pre ? pre.getBoundingClientRect() : null, invR = inv ? inv.getBoundingClientRect() : null;
                    return {
                        panelFits: panelR.left >= -0.5 && panelR.right <= innerWidth + 0.5 && panelR.bottom <= innerHeight + 0.5,
                        bubbleInPanel: br.left >= panelR.left - 0.5 && br.right <= panelR.right + 0.5 && br.right <= bodyR.right + 0.5 && br.right <= rowR.right + 0.5,
                        preFits: !!preR && preR.left >= br.left - 0.5 && preR.right <= br.right + 0.5,
                        preScroll: !!pre && pre.scrollWidth > pre.clientWidth,
                        invalidFits: !!invR && invR.left >= br.left - 0.5 && invR.right <= br.right + 0.5,
                        rowOverflowX: row.scrollWidth <= row.clientWidth + 1,
                        msgsOverflowX: msgs.scrollWidth <= msgs.clientWidth + 1,
                        docFits: document.documentElement.scrollWidth <= innerWidth + 1,
                    };
                }"""
            )
            check(
                "mobile Markdown reply stays inside the panel; long code scrolls inside its pre and invalid citations wrap",
                all(mm_geo.values()),
                mm_geo,
            )
            mmctx.close()

            # CORS failure: explicit guidance, no proxy/backend fallback.
            configure(apage, nocors_url, SECRET, "mock-model")
            posts_before_cors = len(post_requests())
            m_cors = send_and_expect_error(apage, "CORS 测试")
            posts_after_cors = len(post_requests())
            cors_orb = orb_info(apage)
            check("CORS failure explicitly mentions browser-direct/CORS and does not fall back", "CORS" in m_cors["meta"] and "浏览器直连" in m_cors["meta"] and "无法连接" in m_cors["meta"] and m_cors["bubble"].strip() == "请求失败" and posts_after_cors == posts_before_cors and cors_orb["state"] == "error", (m_cors, posts_before_cors, posts_after_cors, cors_orb["state"]))

            # Final key-leak snapshot after every request/error path.
            leak = apage.evaluate(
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
            check("API key remains absent from DOM/panel/data/exports/localStorage after API flows", all(SECRET not in x for x in [leak["html"], leak["panel"], leak["data"], leak["exportHtml"], leak["svg"], leak["md"], leak["opml"], leak["ls"]]) and leak["ss"] == SECRET and SECRET not in leak["lsConfig"], "secret leaked after API flow")
            check("API requests were recorded by the mock service", len(post_requests()) >= 10, len(post_requests()))
            actx.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()

    # ------------------------------------------------------------------
    # Global logs/errors/secret checks
    # ------------------------------------------------------------------
    serious_errors = [e for e in page_errors if "favicon" not in e.lower()]
    check("no uncaught page errors across all Copilot scenarios", not serious_errors, serious_errors[:3])
    secret_logs = [(tag, typ, text) for tag, typ, text in console_logs if SECRET in text]
    check("API key never appears in console output", not secret_logs, secret_logs[:3])

    passed = sum(1 for _, c, _ in checks if c)
    failed = len(checks) - passed
    print(f"\nCOPILOT RESULT: {passed} passed, {failed} failed")
    print(f"artifacts: {ART}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
