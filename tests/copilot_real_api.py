#!/usr/bin/env python3
"""Optional real DeepSeek API acceptance test for Knowledge Copilot.

Requires a real key in the ``DEEPSEEK_API_KEY`` environment variable and makes
network calls to ``https://api.deepseek.com``. The key is read only from the
process environment, used in browser storage for the test page, and never
printed, saved to artifacts, or included in reports. Only safe summaries and
status booleans are written to stdout.

The test seeds the legacy (broken) Edge configuration in a fresh browser
profile: Base URL ``https://www.deepseek.com`` with model
``deepseek-v4.1-flash``. After reload it verifies automatic migration to
``https://api.deepseek.com`` + ``deepseek-flash``, opens the Copilot panel,
sends a real streaming chat prompt, and checks HTTP 200 / SSE / rendered answer
/ Orb return-to-idle plus key-leak boundaries.

Usage:
    set DEEPSEEK_API_KEY=sk-... && python -X utf8 tests/copilot_real_api.py
    python -X utf8 tests/copilot_real_api.py --headed
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
HTML_PATH = ROOT / "mindcanvas.html"
PROMPT = "只回复四个字：连接成功"


def find_browser() -> str | None:
    candidates = [
        os.environ.get("CHROME_PATH"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--timeout", type=float, default=100.0, help="seconds to wait for the real model reply")
    args = ap.parse_args()

    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        print("DEEPSEEK_API_KEY is not set. Real API test not run.")
        return 2
    if len(key) < 12:
        print("DEEPSEEK_API_KEY looks invalid (too short). Real API test not run.")
        return 2

    def sanitize(value: object) -> str:
        text = str(value)
        if key:
            text = text.replace(key, "[REDACTED]")
        text = re.sub(r"\bsk-[A-Za-z0-9_\-]{6,}", "[REDACTED]", text)
        text = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1[REDACTED]", text)
        return text

    chrome = find_browser()
    if not chrome:
        print("No Chrome/Edge found; set CHROME_PATH. Real API test not run.")
        return 2

    checks: list[tuple[str, bool, str]] = []
    page_errors: list[str] = []
    console_logs: list[tuple[str, str]] = []
    console_secret_found = {"value": False}
    api_responses: list[dict] = []

    def check(name: str, cond: bool, detail: object = "") -> None:
        safe_detail = sanitize(detail) if detail else ""
        checks.append((name, bool(cond), safe_detail))
        print(("  ok    " if cond else "  FAIL  ") + name + (f"  [{safe_detail}]" if safe_detail and not cond else ""))

    def poll(fn, pred, desc: str, timeout: float):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            last = fn()
            if pred(last):
                return last
            time.sleep(0.1)
        raise AssertionError(f"timeout waiting for {desc}; last={sanitize(last)}")

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome, headless=not args.headed)
            ctx = browser.new_context(viewport={"width": 1400, "height": 900}, offline=False)
            page = ctx.new_page()
            page.set_default_timeout(45000)
            page.on("pageerror", lambda e: page_errors.append(sanitize(e)))

            def on_console(m):
                if key in m.text:
                    console_secret_found["value"] = True
                console_logs.append((m.type, sanitize(m.text)))

            page.on("console", on_console)

            def on_response(resp):
                try:
                    if resp.request.method == "POST" and resp.url.split("?", 1)[0].endswith("/chat/completions"):
                        headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
                        post_data = resp.request.post_data or ""
                        api_responses.append({
                            "url": resp.url,
                            "status": resp.status,
                            "content_type": headers.get("content-type", ""),
                            "post_has_key": key in post_data,
                            "post_model": (json.loads(post_data).get("model") if post_data.strip().startswith("{") else None),
                            "post_stream": (json.loads(post_data).get("stream") if post_data.strip().startswith("{") else None),
                            "post_has_prompt": PROMPT in post_data,
                        })
                except Exception:
                    pass

            page.on("response", on_response)

            page.goto(HTML_PATH.resolve().as_uri(), wait_until="load")
            page.wait_for_timeout(700)

            # Seed legacy saved config + session key, mirroring a real user profile.
            page.evaluate(
                """(secret) => {
                    localStorage.setItem('mindcanvas.copilot.config', JSON.stringify({baseUrl: 'https://www.deepseek.com', model: 'deepseek-v4.1-flash'}));
                    sessionStorage.setItem('mindcanvas.copilot.key', secret);
                }""",
                key,
            )
            page.reload(wait_until="load")
            page.wait_for_timeout(800)

            migrated = page.evaluate(
                """(secret) => ({
                    config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}'),
                    rawConfig: localStorage.getItem('mindcanvas.copilot.config') || '',
                    ls: JSON.stringify(localStorage),
                    html: document.documentElement.outerHTML,
                    data: JSON.stringify(MindCanvas.getData()),
                    sessionMatches: sessionStorage.getItem('mindcanvas.copilot.key') === secret,
                    label: document.querySelector('#cpModelLabel').textContent.trim(),
                    online: document.querySelector('#cpModelLabel').classList.contains('online'),
                    state: document.querySelector('#copilotOrb').dataset.state
                })""",
                key,
            )
            check("legacy DeepSeek config migrates to official API host and supported model", migrated["config"] == {"baseUrl": "https://api.deepseek.com", "model": "deepseek-flash"}, migrated["config"])
            check("migrated session key is present only in sessionStorage", migrated["sessionMatches"] and key not in migrated["ls"] and key not in migrated["rawConfig"] and key not in migrated["html"] and key not in migrated["data"] and migrated["label"] == "deepseek-flash" and migrated["online"] and migrated["state"] == "idle", "session key isolation failed")

            page.locator("#copilotOrb").click()
            page.wait_for_timeout(220)
            page.locator("#cpInput").fill(PROMPT)
            page.locator("#cpSend").click()

            def last_assistant():
                return page.evaluate(
                    """() => {
                        const ms = [...document.querySelectorAll('#cpMessages .cp-msg')];
                        const last = ms[ms.length - 1];
                        const orb = document.querySelector('#copilotOrb');
                        return {
                            count: ms.length,
                            role: last ? (last.classList.contains('user') ? 'user' : 'assistant') : '',
                            bubble: last?.querySelector('.cp-bubble')?.innerText || '',
                            meta: (last?.querySelector('.cp-msg-meta') && !last.querySelector('.cp-msg-meta').hidden) ? last.querySelector('.cp-msg-meta').innerText : '',
                            error: !!last?.classList.contains('error'),
                            typing: !!last?.querySelector('.cp-typing'),
                            stopHidden: document.querySelector('#cpStop').hidden,
                            orbState: orb.dataset.state,
                            orbStatus: document.querySelector('#cpOrbStatus')?.textContent || ''
                        };
                    }"""
                )

            reply = poll(
                last_assistant,
                lambda s: s["count"] >= 2 and s["role"] == "assistant" and not s["typing"] and bool(s["bubble"].strip()) and (s["stopHidden"] or s["error"]),
                "real DeepSeek reply",
                args.timeout,
            )
            poll(lambda: len(api_responses), lambda n: n >= 1, "real DeepSeek response event", 10)
            resp = api_responses[-1]
            check("real request targets official DeepSeek Chat Completions with migrated model", resp["url"].split("?", 1)[0] == "https://api.deepseek.com/chat/completions" and resp["status"] == 200 and "text/event-stream" in resp["content_type"].lower() and resp["post_model"] == "deepseek-flash" and resp["post_stream"] is True and resp["post_has_prompt"] and not resp["post_has_key"], {k: resp[k] for k in ("url", "status", "content_type", "post_model", "post_stream", "post_has_prompt", "post_has_key")})
            check("real streamed reply renders as a non-error assistant answer", not reply["error"] and not reply["typing"] and not reply["meta"] and bool(reply["bubble"].strip()), {"error": reply["error"], "typing": reply["typing"], "meta": reply["meta"], "chars": len(reply["bubble"])})
            check("Liquid Orb returns to idle after real reply", reply["orbState"] == "idle" and reply["orbStatus"] == "" and reply["stopHidden"], {"state": reply["orbState"], "status": reply["orbStatus"]})

            final = page.evaluate(
                """() => ({
                    html: document.documentElement.outerHTML,
                    panel: document.querySelector('#copilotPanel').innerText,
                    data: JSON.stringify(MindCanvas.getData()),
                    exportHtml: MindCanvas.exportHTML(),
                    svg: MindCanvas.exportSVG(),
                    md: MindCanvas.toMarkdownFull(),
                    opml: MindCanvas.toOpml(),
                    ls: JSON.stringify(localStorage),
                    config: JSON.parse(localStorage.getItem('mindcanvas.copilot.config') || '{}')
                })"""
            )
            check("API key is absent from DOM/panel/data/exports/localStorage after real call", all(key not in x for x in [final["html"], final["panel"], final["data"], final["exportHtml"], final["svg"], final["md"], final["opml"], final["ls"], final["config"].get("baseUrl", ""), final["config"].get("model", "")]), "key leaked into page data")
            console_secret = console_secret_found["value"]
            check("API key never appears in browser console output", not console_secret, "key leaked to console")
            check("no uncaught page errors during real API call", not page_errors, page_errors[:3])

            ctx.close()
            browser.close()
    except Exception as exc:
        print("REAL DEEPSEEK API TEST ERROR: " + sanitize(exc)[:500])
        return 1

    passed = sum(1 for _, cond, _ in checks if cond)
    failed = len(checks) - passed
    safe_resp = api_responses[-1] if api_responses else {}
    print(f"\nREAL DEEPSEEK API RESULT: {passed} passed, {failed} failed")
    print(f"safe summary: endpoint={safe_resp.get('url', 'n/a').split('?', 1)[0]} status={safe_resp.get('status', 'n/a')} content_type={safe_resp.get('content_type', 'n/a')} model={safe_resp.get('post_model', 'n/a')}")
    print(f"response chars: {len(reply['bubble']) if 'reply' in locals() else 0}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
