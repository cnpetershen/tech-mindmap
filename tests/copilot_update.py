#!/usr/bin/env python3
"""Browser acceptance tests for MindCanvas Knowledge Copilot M3.2.

Verifies the human-reviewed "AI update-node proposal" workflow in the real
single-file ``mindcanvas.html`` opened from ``file://``:

* update-mode entry/exit, mutual exclusion with add-node mode, preserved
  read-only defaults, unconfigured behaviour;
* structured JSON update proposals over mocked OpenAI-compatible SSE (fenced
  JSON, prefix/suffix extraction, chunked streaming, gated streaming bubble,
  parse failures, non-SSE, HTTP errors, SSE errors, missing [DONE], empty
  responses and user stop);
* strict validation / blocked reasons: unknown top-level or per-item fields,
  illegal ops, bad targets/context, invalid fields/original/suggested, snapshot
  mismatch, empty titles, empty reasons, no-op updates, limits (30 raw / 10
  valid), redaction and untrusted-HTML-as-text safety;
* per-field review (title / note / tags individually and combined), full
  current-node snapshot, before/after diff, per-item editing, accept / reject /
  restore, accept != execute, validation after edits;
* final confirmation view (full list, target ID, fields, reason, full diff),
  pre-confirm data invariants, cancel in review and confirmation, Esc layering,
  settings overlay, panel close / reopen restore, keyboard focus flow;
* target-change protection (title, note including same-length edits, tags,
  deletion, doc replacement) with latched stale batches, confirm-page blocking,
  rejected-item staleness isolation, and update proposals ignoring parent /
  child / sibling structure changes;
* atomic multi-item / multi-node updates: no partial write when any accepted
  item is stale or invalid, one history entry for an accepted batch, single
  undo / redo, rejected / pending / blocked exclusion, preservation of custom
  fields, children and relations;
* rollback when the commit path throws, without recording history;
* normal read-only chat history excludes update proposal turns; API key never
  leaks into the document, storage, exports, DOM or error output;
* light/dark themes, 390x844 touch layout and keyboard accessibility.

All model replies come from the local threaded mock server started by the
shared M3.1 test helpers. This is front-end / workflow acceptance only, not a
real external model API test.

Usage:
    python -X utf8 tests/copilot_update.py
    python -X utf8 tests/copilot_update.py --headed
    set CHROME_PATH=C:\\path\\to\\chrome.exe && python -X utf8 tests/copilot_update.py
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent))
import copilot_write as base  # noqa: E402

ROOT = base.ROOT
HTML_PATH = base.HTML_PATH
ART = base.ART
SECRET = base.SECRET
FIXTURE = base.FIXTURE
find_browser = base.find_browser
start_mock_server = base.start_mock_server
find_node = base.find_node
child_ids = base.child_ids
find_parent = base.find_parent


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
        kw.setdefault("chunk", 64)
        kw.setdefault("delay", 0.001)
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
                    updText: q('#cpUpdateProposalBtn').textContent,
                    updPressed: q('#cpUpdateProposalBtn').getAttribute('aria-pressed'),
                    updDisabled: q('#cpUpdateProposalBtn').disabled,
                    placeholder: q('#cpInput').placeholder,
                    emptyText: q('#cpEmptyText').textContent,
                    emptyHidden: q('#cpEmpty').hidden,
                    modelLabel: q('#cpModelLabel').textContent,
                    settingsMsg: q('#cpSettingsMsg').textContent,
                    propTitle: q('#cpProposalTitle').textContent,
                    propBanner: q('#cpProposalBanner').textContent,
                    confirmTitle: q('#cpConfirmTitle').textContent,
                    confirmBanner: q('#cpConfirmBanner').textContent,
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
                        fields: [...card.querySelectorAll('[data-prop-field]')].map(i => i.dataset.propField),
                        title: card.querySelector('[data-prop-field=title]')?.value ?? '',
                        note: card.querySelector('[data-prop-field=note]')?.value ?? '',
                        tags: card.querySelector('[data-prop-field=tags]')?.value ?? '',
                        disabled: [...card.querySelectorAll('[data-prop-field]')].every(i => i.disabled),
                        buttons: [...card.querySelectorAll('[data-prop-act]')].map(b => ({act: b.dataset.propAct, label: b.textContent, disabled: b.disabled})),
                        error: card.querySelector('[data-prop-err]')?.textContent || '',
                        staleText: card.querySelector('.cp-prop-error:not([data-prop-err])')?.textContent || '',
                        currentHead: card.querySelector('.cp-current-head')?.textContent || '',
                        current: Object.fromEntries([...card.querySelectorAll('[data-current-field]')].map(r => [r.dataset.currentField, r.querySelector('.cp-current-val')?.textContent || ''])),
                        diffs: Object.fromEntries([...card.querySelectorAll('[data-diff-field]')].map(r => [r.dataset.diffField, {
                            label: r.querySelector('.cp-diff-field-label')?.textContent || '',
                            before: r.querySelector('.cp-diff-before .cp-diff-val')?.textContent || '',
                            after: r.querySelector('.cp-diff-after .cp-diff-val')?.textContent || ''
                        }])),
                        reason: card.querySelector('.cp-prop-reason')?.textContent || ''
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
                    title: txt('#cpConfirmTitle'), banner: txt('#cpConfirmBanner'),
                    meta: txt('#cpConfirmMeta'), summary: txt('#cpConfirmSummary'),
                    warnShown: !q('#cpConfirmWarn').hidden, warn: txt('#cpConfirmWarn'),
                    applyDisabled: q('#cpConfirmApply').disabled, applyText: txt('#cpConfirmApply'),
                    items: [...document.querySelectorAll('#cpConfirmList .cp-confirm-item')].map(x => x.innerText),
                    itemData: [...document.querySelectorAll('#cpConfirmList .cp-confirm-item')].map(el => ({
                        text: el.innerText,
                        reason: el.querySelector('.cp-confirm-reason')?.textContent || '',
                        diffs: Object.fromEntries([...el.querySelectorAll('[data-diff-field]')].map(r => [r.dataset.diffField, {
                            label: r.querySelector('.cp-diff-field-label')?.textContent || '',
                            before: r.querySelector('.cp-diff-before .cp-diff-val')?.textContent || '',
                            after: r.querySelector('.cp-diff-after .cp-diff-val')?.textContent || ''
                        }]))
                    })),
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

    def rects(page, sel: str) -> list[dict]:
        return page.evaluate(
            """(sel) => [...document.querySelectorAll(sel)].map(el => {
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
        for _ in range(12):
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
        elif st["updText"].startswith("继续审核提案"):
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(110)
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)
        st = view_state(page)
        if st["updPressed"] == "true":
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(80)
        st = view_state(page)
        if st["btnPressed"] == "true":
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

    def enter_update_mode(page) -> None:
        st = view_state(page)
        if st["updText"].startswith("继续审核提案"):
            raise AssertionError("unexpected active update batch before sending: " + st["updText"])
        if st["updPressed"] != "true":
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(70)

    def start_update(page, key: str, proposals=None, *, raw=None, fenced=False, before="", after="", top=None, cue="更新建议") -> int:
        text = raw if raw is not None else proposal_text(proposals if proposals is not None else [], top=top, fenced=fenced, before=before, after=after)
        queue_raw(key, text)
        enter_update_mode(page)
        n0 = len(messages(page))
        send(page, f"PROP:{key} {cue}")
        wait_review(page)
        return n0

    def send_update_custom(page, key: str, spec: dict) -> int:
        queue("PROP:" + key, spec)
        enter_update_mode(page)
        n0 = len(messages(page))
        send(page, f"PROP:{key} 测试更新请求")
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

    def set_node_tags(page, nid: str, text: str) -> None:
        blur(page)
        page.evaluate("(id) => MindCanvas.select(id)", nid)
        page.wait_for_timeout(100)
        page.locator('#toolbar [data-act="inspector"]').click()
        page.wait_for_function("() => !document.querySelector('#inspector').hidden", timeout=3000)
        page.wait_for_timeout(60)
        page.locator("#fTags").fill(text)
        page.wait_for_timeout(140)
        page.keyboard.press("Escape")
        page.wait_for_timeout(180)

    def active_el(page) -> dict:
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
        page.wait_for_timeout(160)

    def redo_once(page) -> None:
        blur(page)
        page.keyboard.press("Control+y")
        page.wait_for_timeout(160)

    def update_item(nid, fields, original, suggested, reason="因为需要更新") -> dict:
        return {
            "op": "update_node",
            "targetId": nid,
            "fields": fields,
            "original": original,
            "suggested": suggested,
            "reason": reason,
        }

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
            # 1. Entry, mutual exclusion, preserved read-only defaults, unconfigured
            # ==================================================================
            print("\n== 1. update entry / mode exclusivity / read-only defaults / unconfigured ==")
            check("copilot panel starts hidden with the fixed Orb available", page.locator("#copilotPanel").is_hidden() and page.locator("#copilotOrb").is_visible())
            ensure_panel(page)
            st = view_state(page)
            check(
                "default chat keeps read-only footer, add and update toggles, placeholder and context bar",
                st["chat"] and st["hint"] == "只读上下文 · 不修改导图"
                and st["btnText"] == "＋ 新增节点提案" and st["btnPressed"] == "false" and not st["btnDisabled"]
                and st["updText"] == "✎ 更新节点提案" and st["updPressed"] == "false" and not st["updDisabled"]
                and st["placeholder"] == "输入消息…（Enter 发送）" and page.locator("#cpContextBar").inner_text().find("只读") >= 0,
                st,
            )
            check(
                "unconfigured default empty state still describes read-only chat without map mutation",
                page.locator("#cpEmptyText").inner_text().find("不会修改导图内容") >= 0 and page.locator("#cpEmptyText").inner_text().find("只读当前导图") >= 0,
                page.locator("#cpEmptyText").inner_text(),
            )
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(100)
            st = view_state(page)
            check(
                "clicking update toggle switches footer, button, placeholder, empty wording and toast",
                st["updText"] == "退出更新模式" and st["updPressed"] == "true" and st["btnText"] == "＋ 新增节点提案" and st["btnPressed"] == "false"
                and st["hint"] == "更新提案模式 · 确认后才写入" and st["placeholder"] == "描述想更新的节点或内容…（Enter 发送更新提案请求）"
                and "更新节点提案模式" in st["emptyText"] and "确认前不会修改导图" in st["emptyText"]
                and st["toast"] == "已进入更新节点提案模式：最终确认前不会修改知识库",
                st,
            )
            before_msgs = len(messages(page))
            posts_before = len(post_requests())
            send(page, "PROP:nokey 没有配置模型时的更新提案")
            page.wait_for_timeout(180)
            st = view_state(page)
            check(
                "unconfigured update send opens settings and makes no request, message or document change",
                st["settings"] and st["settingsMsg"] == "请先填写 Base URL、API Key 与 Model 后再开始对话。"
                and len(post_requests()) == posts_before and len(messages(page)) == before_msgs and data(page)["root"]["id"] == "root",
                (st, len(post_requests()), len(messages(page))),
            )
            page.locator("#cpSettingsCancel").click()
            page.wait_for_timeout(100)
            st = view_state(page)
            check(
                "cancelling settings from update mode returns to chat with update mode still on",
                st["chat"] and st["updPressed"] == "true" and st["hint"] == "更新提案模式 · 确认后才写入",
                st,
            )
            # Mutual exclusion with add-node mode.
            page.locator("#cpProposalBtn").click()
            page.wait_for_timeout(90)
            st = view_state(page)
            check(
                "entering add-node mode exits update mode (mutually exclusive)",
                st["btnText"] == "退出提案模式" and st["btnPressed"] == "true" and st["updText"] == "✎ 更新节点提案" and st["updPressed"] == "false"
                and st["hint"] == "提案模式 · 确认后才写入" and st["placeholder"].find("新增") >= 0
                and st["toast"] == "已进入新增节点提案模式：最终确认前不会修改知识库",
                st,
            )
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(90)
            st = view_state(page)
            check(
                "entering update mode exits add-node mode and restores update wording",
                st["updText"] == "退出更新模式" and st["updPressed"] == "true" and st["btnText"] == "＋ 新增节点提案" and st["btnPressed"] == "false"
                and st["hint"] == "更新提案模式 · 确认后才写入",
                st,
            )
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(90)
            st = view_state(page)
            check(
                "exiting update mode restores default read-only hints, placeholder and wording",
                st["updText"] == "✎ 更新节点提案" and st["updPressed"] == "false" and st["hint"] == "只读上下文 · 不修改导图"
                and st["placeholder"] == "输入消息…（Enter 发送）" and st["emptyText"].find("不会修改导图内容") >= 0,
                st,
            )

            configure(page)
            st = view_state(page)
            check(
                "saving local API settings closes settings and keeps default read-only footer",
                st["chat"] and not st["settings"] and st["modelLabel"] == "mock-model" and st["hint"] == "只读上下文 · 不修改导图",
                st,
            )

            # ==================================================================
            # 2. Streaming, review UI, editing, accept/reject, confirm & Esc flow
            # ==================================================================
            print("\n== 2. streaming update proposal, review editing, confirm flow & history ==")
            orig = load_fixture(page)
            check(
                "fixture loaded with custom field, children, note/tags and relations",
                find_node(orig, "a").get("customKeep") == "keep-me" and child_ids(find_node(orig, "a")) == ["a1", "a2"]
                and find_node(orig, "a").get("tags") == ["t1"] and len(orig.get("relations") or []) == 1,
                orig,
            )

            server_state["gate"].clear()
            queue("PROP:gate", {
                "kind": "gated",
                "first": '{"proposals":[{"op":"update_node","targetId":"a","fields":["title","note"],"original":{"title":"节点A","note":"A 的备注"},"suggested":{"title":"流式更新',
                "content": '标题","note":"流式新备注"},"reason":"流式理由"}]}',
                "wait": 8.0,
            })
            enter_update_mode(page)
            n0 = len(messages(page))
            send(page, "PROP:gate 流式更新提案")
            typing_msg = poll(
                lambda: messages(page),
                lambda ms: len(ms) >= n0 + 2 and ms[-1]["role"] == "assistant" and ms[-1]["typing"],
                "typing bubble while update proposal stream is held",
                timeout=5.0,
            )[-1]
            check(
                "update proposal streaming bubble shows only typing dots, not partial JSON or review view",
                typing_msg["typing"] and typing_msg["bubble"].strip() == "" and "proposals" not in typing_msg["bubble"]
                and not view_state(page)["proposal"] and not view_state(page)["confirm"] and data(page) == orig,
                typing_msg,
            )
            server_state["gate"].set()
            ps = wait_review(page)
            ms = messages(page)
            st = view_state(page)
            card = ps["cards"][0]
            check(
                "gated stream completes into an update review batch with summary bubble",
                len(ps["cards"]) == 1 and card["status"] == "待审核" and card["op"] == "更新节点"
                and not ms[-1]["typing"]
                and ms[-1]["bubble"] == "已生成 1 条待审核更新提案。请在审核页逐项核对修改前后差异并接受或拒绝；接受不等于执行，最终确认前不会修改知识库。",
                (ps, ms[-1]),
            )
            check(
                "user update turn carries update-mode metadata; review title/banner/meta reflect update flow",
                ms[-2]["role"] == "user" and "更新节点提案模式（最终确认前不写入）" in ms[-2]["meta"] and "PROP:gate" in ms[-2]["bubble"]
                and st["proposal"] and st["propTitle"] == "审核更新节点提案" and "更新现有节点标题、正文或标签" in st["propBanner"]
                and ps["meta"].startswith("批次 #") and ps["meta"].endswith("可审核 1 条更新 · 已接受 0 条")
                and st["updText"] == "继续审核提案（1）" and st["updPressed"] == "true" and st["updDisabled"] is False
                and st["btnDisabled"] is True and st["btnText"] == "＋ 新增节点提案"
                and st["hint"] == "更新提案模式 · 确认后才写入",
                (ms[-2], st, ps["meta"]),
            )
            req_body = last_post().get("body") or {}
            sys_prompt = (req_body.get("messages") or [{}])[0].get("content", "")
            check(
                "update requests use a dedicated update system prompt + context, not read-only/add prompts or chat history",
                len(req_body.get("messages") or []) == 2 and req_body.get("stream") is True and req_body.get("model") == "mock-model"
                and "更新节点提案" in sys_prompt and "update_node" in sys_prompt and "original" in sys_prompt and "suggested" in sys_prompt
                and "只能提出更新现有节点标题、正文或标签" in sys_prompt and "【本轮知识上下文】" in sys_prompt and "id=a" in sys_prompt
                and "只读知识库助手" not in sys_prompt and "本阶段只读" not in sys_prompt and "只能提出新增子节点或新增同级节点" not in sys_prompt
                and "PROP:gate 流式更新提案" in req_body["messages"][1]["content"] and "更新现有节点标题、正文或标签的提案" in req_body["messages"][1]["content"],
                req_body,
            )
            check(
                "update review card shows full current snapshot, per-field before/after diff, reason and only listed inputs",
                card["fields"] == ["title", "note"]
                and card["currentHead"].find("当前节点完整内容") >= 0
                and card["current"] == {"title": "节点A", "note": "A 的备注", "tags": "t1"}
                and set(card["diffs"].keys()) == {"title", "note"}
                and card["diffs"]["title"]["before"] == "节点A" and card["diffs"]["title"]["after"] == "流式更新标题"
                and card["diffs"]["note"]["before"] == "A 的备注" and card["diffs"]["note"]["after"] == "流式新备注"
                and card["reason"] == "理由：流式理由" and card["error"] == ""
                and card["title"] == "流式更新标题" and card["note"] == "流式新备注"
                and ps["nextDisabled"] and ps["nextText"] == "下一步：最终确认"
                and "共 1 条可审核更新提案" in ps["summary"] and "请至少接受一条有效提案" in ps["summary"]
                and data(page) == orig,
                card,
            )

            # Live editing updates diff and keeps document untouched.
            fill_prop(page, 0, "title", "  手工修改标题  ")
            fill_prop(page, 0, "note", "  第一行  \n第二行\t ")
            ps = props_state(page)
            card = ps["cards"][0]
            check(
                "editing title/note updates canonical after-diff live without touching the document",
                card["diffs"]["title"]["after"] == "手工修改标题" and card["diffs"]["note"]["after"] == "第一行\n第二行"
                and card["status"] == "待审核" and ps["nextDisabled"] and data(page) == orig,
                card,
            )

            click_prop(page, 0, "accept")
            ps = props_state(page)
            card = ps["cards"][0]
            check(
                "accept marks update card accepted and enables next without writing",
                card["status"] == "已接受" and "status-accepted" in card["cls"] and ps["nextDisabled"] is False
                and ps["nextText"] == "下一步：最终确认（1 项）" and "接受不等于执行" in ps["summary"] and data(page) == orig,
                ps,
            )
            check(
                "accepted update card exposes accepted/reject/restore actions with disabled states",
                [(b["act"], b["disabled"]) for b in card["buttons"]] == [("accept", True), ("reject", False), ("pending", False)],
                card["buttons"],
            )

            # Empty title after acceptance blocks next.
            fill_prop(page, 0, "title", "   ")
            ps = props_state(page)
            check(
                "clearing an accepted update title shows error, updates diff and disables next",
                ps["cards"][0]["error"] == "标题不能为空。" and ps["cards"][0]["diffs"]["title"]["after"] == "（空）"
                and ps["nextDisabled"] and ps["warnShown"] and "未通过校验" in ps["warn"],
                ps,
            )
            fill_prop(page, 0, "title", "节点A")
            fill_prop(page, 0, "note", "A 的备注")
            ps = props_state(page)
            check(
                "editing all accepted fields back to the original snapshot triggers no-op validation and blocks next",
                "未产生任何修改" in ps["cards"][0]["error"] and ps["nextDisabled"] and ps["warnShown"],
                ps,
            )
            fill_prop(page, 0, "title", "手工修改标题")
            fill_prop(page, 0, "note", "第一行\n第二行")
            ps = props_state(page)
            check(
                "restoring a real change re-enables next and clears the error",
                not ps["nextDisabled"] and ps["cards"][0]["error"] == ""
                and ps["cards"][0]["diffs"]["note"]["after"] == "第一行\n第二行",
                ps,
            )

            # Reject / restore / accept again.
            click_prop(page, 0, "reject")
            ps = props_state(page)
            check(
                "reject disables next and shows rejected status plus restore action",
                ps["cards"][0]["status"] == "已拒绝" and "status-rejected" in ps["cards"][0]["cls"] and ps["nextDisabled"]
                and [(b["act"], b["disabled"]) for b in ps["cards"][0]["buttons"]] == [("accept", False), ("reject", True), ("pending", False)],
                ps,
            )
            click_prop(page, 0, "pending")
            ps = props_state(page)
            check(
                "restoring to pending returns the card to pending and preserves edits",
                ps["cards"][0]["status"] == "待审核" and ps["nextDisabled"] and ps["cards"][0]["title"].strip() == "手工修改标题"
                and ps["cards"][0]["status"] == "待审核" and data(page) == orig,
                ps,
            )
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            st = view_state(page)
            cs = confirm_state(page)
            check(
                "next opens update confirm view with update title/banner/meta and full accepted list",
                st["confirm"] and not st["proposal"] and not st["chat"]
                and cs["title"] == "最终确认更新写入" and "原子写入" in cs["banner"]
                and cs["meta"].startswith("批次 #") and cs["meta"].endswith("将原子写入 1 项节点更新")
                and len(cs["items"]) == 1 and len(cs["itemData"]) == 1
                and "1. 更新节点（标题、正文 / 备注）" in cs["items"][0]
                and "节点A（a）" in cs["items"][0]
                and "理由：流式理由" in cs["items"][0] and cs["itemData"][0]["reason"] == "理由：流式理由"
                and set(cs["itemData"][0]["diffs"].keys()) == {"title", "note"}
                and cs["itemData"][0]["diffs"]["title"]["before"] == "节点A" and cs["itemData"][0]["diffs"]["title"]["after"] == "手工修改标题"
                and cs["itemData"][0]["diffs"]["note"]["before"] == "A 的备注" and cs["itemData"][0]["diffs"]["note"]["after"] == "第一行\n第二行"
                and cs["applyDisabled"] is False and cs["applyText"] == "确认写入（1 项）"
                and "仅以上已接受且通过目标校验的节点更新会在最终确认后原子写入" in cs["summary"]
                and data(page) == orig,
                cs,
            )

            # Esc / chat / settings / panel reopen during update flow.
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
            st = view_state(page)
            ps = props_state(page)
            check(
                "Escape from update confirm returns to review with accepted state preserved and no write",
                st["proposal"] and not st["confirm"] and len(ps["cards"]) == 1 and ps["cards"][0]["status"] == "已接受" and data(page) == orig,
                (st, ps),
            )
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
            st = view_state(page)
            active = active_el(page)
            check(
                "Escape from update review returns to chat, keeps batch and focuses the update continue button",
                st["chat"] and not st["proposal"] and st["updText"] == "继续审核提案（1）" and st["updPressed"] == "true"
                and st["hint"] == "更新提案模式 · 确认后才写入" and active["id"] == "cpUpdateProposalBtn" and len(notices(page)) == 0 and data(page) == orig,
                (st, active),
            )
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(130)
            check("update continue-review button reopens the pending batch", view_state(page)["proposal"] and props_state(page)["cards"][0]["status"] == "已接受")

            page.locator("#cpSettingsBtn").click()
            page.wait_for_timeout(110)
            st = view_state(page)
            check("settings opened from update review overlays it", st["settings"] and not st["proposal"] and page.locator("#cpProposalView").is_hidden(), st)
            page.locator("#cpSettingsCancel").click()
            page.wait_for_timeout(110)
            check("cancelling settings from update review restores review", view_state(page)["proposal"] and not view_state(page)["settings"])

            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(120)
            page.locator("#cpSettingsBtn").click()
            page.wait_for_timeout(110)
            check("settings opened from update confirm overlays it", view_state(page)["settings"] and page.locator("#cpConfirmView").is_hidden())
            page.keyboard.press("Escape")
            page.wait_for_timeout(140)
            st = view_state(page)
            check("Escape closes settings first and restores update confirm view", st["confirm"] and not st["settings"], st)

            page.locator("#cpCloseBtn").click()
            page.wait_for_timeout(100)
            check("closing the panel hides it without discarding update review state", page.locator("#copilotPanel").is_hidden() and data(page) == orig)
            ensure_panel(page)
            st = view_state(page)
            check("reopening the panel restores update confirm view", st["confirm"] and not st["chat"] and confirm_state(page)["applyText"] == "确认写入（1 项）", st)

            page.locator("#cpConfirmCancel").click()
            page.wait_for_timeout(140)
            st = view_state(page)
            check(
                "cancelling update confirm discards the batch without writing and restores read-only hints",
                st["chat"] and not st["confirm"] and not st["proposal"]
                and st["updText"] == "✎ 更新节点提案" and st["updPressed"] == "false" and st["btnDisabled"] is False and st["updDisabled"] is False
                and st["hint"] == "只读上下文 · 不修改导图" and st["placeholder"] == "输入消息…（Enter 发送）"
                and data(page) == orig and st["toast"] == "已放弃提案，知识库未修改" and len(notices(page)) == 0,
                st,
            )

            # Normal read-only chat after an update turn excludes update proposal turns.
            queue("CHAT:u1", {"kind": "sse", "content": "普通只读回答。"})
            n0 = len(messages(page))
            send(page, "CHAT:u1 普通问题")
            m = wait_turn(page, n0)
            body_msgs = (last_post().get("body") or {}).get("messages") or []
            check(
                "normal read-only chat excludes prior update proposal turns from request history",
                m["bubble"] == "普通只读回答。" and len(body_msgs) == 2 and [x["role"] for x in body_msgs] == ["system", "user"]
                and "只读知识库助手" in body_msgs[0]["content"] and "更新节点提案" not in body_msgs[0]["content"]
                and body_msgs[1]["content"] == "CHAT:u1 普通问题" and all("PROP:gate" not in x["content"] for x in body_msgs),
                body_msgs,
            )
            check("read-only chat after update turns leaves the document unchanged", data(page) == orig)

            # Empty update proposals: summary only, no batch, update mode stays active.
            enter_update_mode(page)
            queue_raw("empty", '{"proposals":[]}')
            n0 = len(messages(page))
            send(page, "PROP:empty 无需更新")
            m = wait_turn(page, n0)
            st = view_state(page)
            check(
                "empty update proposals show summary bubble, create no batch and keep update mode",
                m["bubble"] == "模型没有提出任何更新节点提案，未创建审核批次；知识库未修改。" and not m["error"]
                and st["chat"] and not st["proposal"] and not st["confirm"]
                and st["updText"] == "退出更新模式" and st["updPressed"] == "true" and st["hint"] == "更新提案模式 · 确认后才写入"
                and len(notices(page)) == 0 and data(page) == orig,
                (m, st),
            )
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(90)
            check("exiting update mode after empty proposals restores read-only footer", view_state(page)["updPressed"] == "false" and view_state(page)["hint"] == "只读上下文 · 不修改导图")

            # Fenced JSON + prefix/suffix extraction.
            start_update(page, "fenced", [update_item("a", ["title"], {"title": "节点A"}, {"title": "围栏更新"}, "围栏理由")], fenced=True, cue="围栏")
            ps = props_state(page)
            check("fenced update JSON parses into a review card", len(ps["cards"]) == 1 and ps["cards"][0]["title"] == "围栏更新" and messages(page)[-1]["bubble"].startswith("已生成 1 条待审核更新提案"), ps)
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(130)
            check("cancelling update review restores read-only mode and leaves document untouched", data(page) == orig and view_state(page)["updPressed"] == "false")
            start_update(page, "prefix", [update_item("b", ["tags"], {"tags": []}, {"tags": ["x", "y"]}, "前后缀理由")], before="说明：", after=" 结束。", cue="前后缀")
            ps = props_state(page)
            check(
                "prefix/suffix wrapped update JSON extracts and tags-only diff renders normalized with empty original",
                len(ps["cards"]) == 1 and ps["cards"][0]["fields"] == ["tags"]
                and ps["cards"][0]["diffs"]["tags"]["before"] == "（无）" and ps["cards"][0]["diffs"]["tags"]["after"] == "x、y"
                and ps["cards"][0]["current"]["tags"] == "（无）",
                ps["cards"],
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)
            check("cancel after wrapped update batch leaves document untouched", data(page) == orig)

            # ==================================================================
            # 3. Individual / combined field updates, clearing, atomic batch undo
            # ==================================================================
            print("\n== 3. title/note/tags individual + combined writes, clearing, atomic batch & undo/redo ==")
            orig = load_fixture(page)
            msg_before_title = len(messages(page))
            notices_before_title = len(notices(page))
            start_update(page, "titleonly", [
                update_item("a", ["title"], {"title": "节点A"}, {"title": "节点A 新标题"}, "只改标题")
            ], cue="只改标题")
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "title-only update card shows only the title input/diff while keeping full current snapshot",
                c0["fields"] == ["title"] and set(c0["diffs"].keys()) == {"title"}
                and c0["current"] == {"title": "节点A", "note": "A 的备注", "tags": "t1"}
                and c0["diffs"]["title"]["before"] == "节点A" and c0["diffs"]["title"]["after"] == "节点A 新标题"
                and c0["reason"] == "理由：只改标题" and data(page) == orig,
                c0,
            )
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check(
                "title-only confirm list contains title diff, target ID and reason",
                cs["title"] == "最终确认更新写入" and len(cs["items"]) == 1
                and "1. 更新节点（标题）：节点A（a）" in cs["items"][0]
                and cs["itemData"][0]["diffs"]["title"] == {"label": "标题", "before": "节点A", "after": "节点A 新标题"}
                and cs["itemData"][0]["diffs"]["title"]["before"] == "节点A"
                and cs["itemData"][0]["reason"] == "理由：只改标题" and data(page) == orig,
                cs,
            )
            msg_before_title_apply = len(messages(page))
            versions_before_title_apply = page.evaluate(
                "async () => { await MindCanvas.versions.flush(); return (await MindCanvas.versions.list()).length; }"
            )
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(360)
            after_title = data(page)
            a_after = find_node(after_title, "a")
            st = view_state(page)
            s = state(page)
            ns = notices(page)
            check(
                "title-only apply updates only text and preserves note, tags, custom fields, children and relations",
                a_after["text"] == "节点A 新标题" and a_after.get("note") == "A 的备注" and a_after.get("tags") == ["t1"]
                and a_after.get("customKeep") == "keep-me" and child_ids(a_after) == ["a1", "a2"]
                and after_title.get("relations") == orig.get("relations")
                and find_node(after_title, "b") == find_node(orig, "b") and find_node(after_title, "c") == find_node(orig, "c"),
                a_after,
            )
            check(
                "after title update: chat/read-only UI, notice, toast, selected last target, dirty and no fake message row",
                st["chat"] and not st["proposal"] and not st["confirm"]
                and st["updPressed"] == "false" and st["updText"] == "✎ 更新节点提案" and st["btnDisabled"] is False and st["updDisabled"] is False
                and st["hint"] == "只读上下文 · 不修改导图" and st["toastShown"] and st["toast"] == "已写入 1 项节点更新变更"
                and len(ns) == notices_before_title + 1
                and ns[-1] == "已写入 1 项节点更新变更（原子提交） · 整批更新作为一条历史记录，可一次撤销或重做；未接受的提案未执行。"
                and s["sel"] == "a" and s["dirty"] is True and len(messages(page)) == msg_before_title_apply,
                (st, s, ns),
            )
            uversions = page.evaluate(
                """async () => {
                    await MindCanvas.versions.flush();
                    const list = await MindCanvas.versions.list();
                    const before = list[1] && list[1].source === 'before-copilot-write' ? await MindCanvas.versions.get(list[1].id) : null;
                    const after = list[0] && list[0].source === 'after-copilot-write' ? await MindCanvas.versions.get(list[0].id) : null;
                    return {count: list.length, sources: list.slice(0, 3).map(x => x.source), beforeDoc: before && before.doc, afterDoc: after && after.doc};
                }"""
            )
            check(
                "confirmed update batch records one before/after Copilot snapshot pair with atomic full documents",
                uversions["count"] == versions_before_title_apply + 2
                and uversions["sources"][:2] == ["after-copilot-write", "before-copilot-write"]
                and uversions["beforeDoc"] == orig and uversions["afterDoc"] == after_title,
                {"before": versions_before_title_apply, "after": uversions["count"], "sources": uversions["sources"]},
            )
            undo_once(page)
            check("one undo reverts the title update exactly to the original document and clean state",
                  data(page) == orig and state(page)["dirty"] is False, state(page))
            redo_once(page)
            check("one redo restores the title update exactly and dirty state",
                  data(page) == after_title and state(page)["dirty"] is True, state(page))

            # Note-only creation on a node without an existing note.
            orig_note = load_fixture(page)
            start_update(page, "noteonly", [
                update_item("a1", ["note"], {"note": ""}, {"note": "  新备注第一行  \r\n第二行\t "}, "补充正文")
            ], cue="只改正文")
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "note-only update card normalizes multiline note and shows empty-to-new diff",
                c0["fields"] == ["note"] and c0["note"] == "新备注第一行\n第二行"
                and c0["current"]["note"] == "（空）" and c0["current"]["title"] == "A1" and c0["current"]["tags"] == "（无）"
                and c0["diffs"]["note"]["before"] == "（空）" and c0["diffs"]["note"]["after"] == "新备注第一行\n第二行",
                c0,
            )
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(340)
            after_note = data(page)
            a1 = find_node(after_note, "a1")
            check(
                "note-only apply creates normalized note on a leaf node and leaves other nodes/fields unchanged",
                a1.get("note") == "新备注第一行\n第二行" and a1.get("text") == "A1" and "tags" not in a1
                and not (a1.get("children") or []) and find_node(after_note, "a").get("note") == "A 的备注"
                and find_node(after_note, "a").get("tags") == ["t1"]
                and notices(page)[-1].startswith("已写入 1 项节点更新变更") and state(page)["dirty"] is True,
                a1,
            )

            # Tags-only normalization on b.
            orig_tags = load_fixture(page)
            start_update(page, "tagsonly", [
                update_item("b", ["tags"], {"tags": []}, {"tags": ["#Alpha", " beta ", "Alpha", "", "x" * 60]}, "整理标签")
            ], cue="只改标签")
            ps = props_state(page)
            c0 = ps["cards"][0]
            expected_tag_input = "Alpha, beta, " + "x" * 40
            check(
                "tags-only update card de-hashes, trims, de-dupes and caps tags in input and diff",
                c0["fields"] == ["tags"] and c0["tags"] == expected_tag_input
                and c0["current"]["tags"] == "（无）"
                and c0["diffs"]["tags"]["before"] == "（无）" and c0["diffs"]["tags"]["after"] == "Alpha、beta、" + "x" * 40,
                c0,
            )
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(340)
            after_tags = data(page)
            b_after = find_node(after_tags, "b")
            check(
                "tags-only apply writes normalized tags and preserves b's title/children and relation endpoints",
                b_after.get("tags") == ["Alpha", "beta", "x" * 40] and b_after.get("text") == "节点B"
                and child_ids(b_after) == ["b1"] and after_tags.get("relations") == orig_tags.get("relations")
                and find_node(after_tags, "a").get("tags") == ["t1"],
                b_after,
            )

            # Combined title + note + tags with clearing note and tags.
            orig_comb = load_fixture(page)
            start_update(page, "combinedclear", [
                update_item(
                    "a", ["title", "note", "tags"],
                    {"title": "节点A", "note": "A 的备注", "tags": ["t1"]},
                    {"title": "最终A", "note": "", "tags": []},
                    "合并更新并清空正文和标签",
                )
            ], cue="合并清空")
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "combined update card shows all three diffs including clearing to empty values",
                c0["fields"] == ["title", "note", "tags"]
                and set(c0["diffs"].keys()) == {"title", "note", "tags"}
                and c0["diffs"]["title"]["before"] == "节点A" and c0["diffs"]["title"]["after"] == "最终A"
                and c0["diffs"]["note"]["before"] == "A 的备注" and c0["diffs"]["note"]["after"] == "（空）"
                and c0["diffs"]["tags"]["before"] == "t1" and c0["diffs"]["tags"]["after"] == "（无）"
                and c0["current"] == {"title": "节点A", "note": "A 的备注", "tags": "t1"},
                c0,
            )
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check(
                "combined confirm shows all three full diffs including clears before writing",
                len(cs["items"]) == 1 and "1. 更新节点（标题、正文 / 备注、标签）" in cs["items"][0]
                and cs["itemData"][0]["diffs"]["title"]["after"] == "最终A"
                and cs["itemData"][0]["diffs"]["note"]["after"] == "（空）"
                and cs["itemData"][0]["diffs"]["tags"]["after"] == "（无）" and data(page) == orig_comb,
                cs,
            )
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(360)
            after_comb = data(page)
            a_comb = find_node(after_comb, "a")
            check(
                "combined apply sets title and removes empty note/tags while preserving custom field, children and relations",
                a_comb["text"] == "最终A" and "note" not in a_comb and "tags" not in a_comb
                and a_comb.get("customKeep") == "keep-me" and child_ids(a_comb) == ["a1", "a2"]
                and after_comb.get("relations") == orig_comb.get("relations"),
                a_comb,
            )
            undo_once(page)
            check("undo restores cleared note/tags and original title in one step", data(page) == orig_comb and state(page)["dirty"] is False, state(page))
            redo_once(page)
            check("redo restores the combined cleared update in one step", data(page) == after_comb and state(page)["dirty"] is True, state(page))

            # Multi-node / multi-field batch: review decisions, atomic single history entry.
            orig_batch = load_fixture(page)
            long_reason = "需要统一更新多个节点并核对完整理由：" + "长" * 150
            batch_props = [
                update_item("a", ["title", "tags"], {"title": "节点A", "tags": ["t1"]}, {"title": "批量A", "tags": ["批量", "重要"]}, long_reason),
                update_item("b", ["note"], {"note": ""}, {"note": "B 新正文"}, "补充B正文"),
                update_item("a2", ["title"], {"title": "A2 已有备注"}, {"title": "A2 新标题"}, "更新A2标题"),
                update_item("c", ["tags"], {"tags": []}, {"tags": ["rejected"]}, "将被拒绝"),
                update_item("root", ["note"], {"note": "根备注"}, {"note": "根备注待审核"}, "保留待审核"),
            ]
            start_update(page, "batch", batch_props, cue="批量原子")
            ps = props_state(page)
            check(
                "multi-node batch renders 5 valid update cards with pending status and blocked-free meta",
                len(ps["cards"]) == 5 and all(c["status"] == "待审核" for c in ps["cards"])
                and ps["meta"].endswith("可审核 5 条更新 · 已接受 0 条")
                and not ps["blockedShown"] and ps["nextDisabled"] and data(page) == orig_batch,
                (ps["meta"], [c["status"] for c in ps["cards"]]),
            )
            fill_prop(page, 0, "title", "批量A（编辑）")
            fill_prop(page, 0, "tags", "#批量, 重要, 批量")
            ps = props_state(page)
            check(
                "editing multi-field update card updates both diffs and normalized tags display",
                ps["cards"][0]["title"] == "批量A（编辑）" and ps["cards"][0]["tags"] == "#批量, 重要, 批量"
                and ps["cards"][0]["diffs"]["title"]["after"] == "批量A（编辑）"
                and ps["cards"][0]["diffs"]["tags"]["after"] == "批量、重要"
                and data(page) == orig_batch,
                ps["cards"][0],
            )
            click_prop(page, 0, "accept")
            click_prop(page, 1, "accept")
            click_prop(page, 2, "accept")
            click_prop(page, 3, "reject")
            ps = props_state(page)
            check(
                "review decisions record 3 accepted, 1 rejected, 1 pending; next ready and document untouched",
                [c["status"] for c in ps["cards"]] == ["已接受", "已接受", "已接受", "已拒绝", "待审核"]
                and ps["nextDisabled"] is False and ps["nextText"] == "下一步：最终确认（3 项）"
                and ps["summary"] == "共 5 条可审核更新提案 · 已接受 3 · 已拒绝 1 · 待审核 1。接受不等于执行；点击下一步核对最终变更清单并再次确认后才会写入。"
                and data(page) == orig_batch,
                (ps["summary"], [c["status"] for c in ps["cards"]]),
            )
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(150)
            cs = confirm_state(page)
            check(
                "batch confirm lists exactly the 3 accepted updates with target IDs, fields, full reason and full diffs",
                cs["meta"].endswith("将原子写入 3 项节点更新") and len(cs["items"]) == 3
                and "1. 更新节点（标题、标签）：节点A（a）" in cs["items"][0]
                and "目标节点：节点A（a）" in cs["items"][0] and "更新字段：标题、标签" in cs["items"][0]
                and cs["itemData"][0]["reason"] == "理由：" + long_reason and long_reason in cs["items"][0]
                and cs["itemData"][0]["diffs"]["title"] == {"label": "标题", "before": "节点A", "after": "批量A（编辑）"}
                and cs["itemData"][0]["diffs"]["tags"] == {"label": "标签", "before": "t1", "after": "批量、重要"}
                and "2. 更新节点（正文 / 备注）：节点B（b）" in cs["items"][1]
                and cs["itemData"][1]["diffs"]["note"]["before"] == "（空）" and cs["itemData"][1]["diffs"]["note"]["after"] == "B 新正文"
                and "3. 更新节点（标题）：A2 已有备注（a2）" in cs["items"][2]
                and "rejected" not in json.dumps(cs["items"], ensure_ascii=False)
                and "根备注待审核" not in json.dumps(cs["items"], ensure_ascii=False)
                and "不执行：1 项已拒绝、1 项待审核。" in cs["summary"]
                and "仅以上已接受且通过目标校验的节点更新会在最终确认后原子写入" in cs["summary"]
                and cs["applyDisabled"] is False and cs["applyText"] == "确认写入（3 项）"
                and data(page) == orig_batch,
                cs,
            )
            notices_before_batch = len(notices(page))
            msg_before_batch = len(messages(page))
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(380)
            after_batch = data(page)
            a_b = find_node(after_batch, "a")
            b_b = find_node(after_batch, "b")
            a2_b = find_node(after_batch, "a2")
            c_b = find_node(after_batch, "c")
            root_b = find_node(after_batch, "root")
            check(
                "atomic batch apply updates all 3 accepted nodes and fields, preserving untouched fields/custom/children",
                a_b["text"] == "批量A（编辑）" and a_b.get("tags") == ["批量", "重要"] and a_b.get("note") == "A 的备注"
                and a_b.get("customKeep") == "keep-me" and child_ids(a_b) == ["a1", "a2"]
                and b_b.get("note") == "B 新正文" and b_b["text"] == "节点B" and child_ids(b_b) == ["b1"]
                and a2_b["text"] == "A2 新标题" and a2_b.get("note") == "A2 备注"
                and after_batch.get("relations") == orig_batch.get("relations"),
                (a_b, b_b, a2_b),
            )
            check(
                "rejected and pending update items are not executed; root and c keep original content",
                "tags" not in c_b and c_b["text"] == "节点C"
                and root_b.get("note") == "根备注" and "根备注待审核" not in json.dumps(after_batch, ensure_ascii=False)
                and "rejected" not in json.dumps(after_batch, ensure_ascii=False),
                (c_b, root_b, after_batch.get("root", {}).get("children")),
            )
            check(
                "after batch write: atomic notice/toast, exactly one notice, no fake message row, last target selected and dirty",
                len(notices(page)) == notices_before_batch + 1
                and "已写入 3 项节点更新变更（原子提交）" in notices(page)[-1]
                and "一条历史记录，可一次撤销或重做" in notices(page)[-1]
                and "未接受的提案未执行" in notices(page)[-1]
                and view_state(page)["toast"] == "已写入 3 项节点更新变更"
                and view_state(page)["updPressed"] == "false" and view_state(page)["hint"] == "只读上下文 · 不修改导图"
                and state(page)["sel"] == "a2" and state(page)["dirty"] is True
                and len(messages(page)) == msg_before_batch,
                (notices(page)[-1], view_state(page)["toast"], state(page)),
            )
            undo_once(page)
            check(
                "a single undo reverts the entire atomic batch (all 3 nodes and fields) to the original document",
                data(page) == orig_batch and state(page)["dirty"] is False,
                (find_node(data(page), "a"), find_node(data(page), "b"), find_node(data(page), "a2")),
            )
            redo_once(page)
            check(
                "a single redo restores the entire atomic batch exactly",
                data(page) == after_batch and state(page)["dirty"] is True, state(page),
            )

            # ==================================================================
            # 4. Strict validation / blocked matrix / limits / redaction & DOM safety
            # ==================================================================
            print("\n== 4. validation, blocked reasons, limits, redaction & DOM safety ==")
            orig_val = load_fixture(page)
            valid_updates = [
                update_item("a", ["title", "note"], {"title": "节点A", "note": "A 的备注"}, {"title": " 有效更新一 ", "note": "  第一行  \r\n第二行\t "}, "理由一"),
                update_item("b", ["tags"], {"tags": []}, {"tags": ["#T1", " T1 ", "", "x" * 60, "T2"]}, "理由二"),
                update_item("a2", ["note"], {"note": "A2 备注"}, {"note": ""}, "理由三"),
                update_item("a", ["title"], {"title": "节点A"}, {"title": "有效四"}, "r" * 400),
            ]
            blocked_a = [
                ("oops", "更新提案必须是 JSON 对象"),
                (None, "更新提案必须是 JSON 对象"),
                ([1, 2], "更新提案必须是 JSON 对象"),
                ({**update_item("a", ["title"], {"title": "节点A"}, {"title": "越权"}, "r"), "delete": True},
                 "更新提案包含不允许的字段（仅允许 op/targetId/fields/original/suggested/reason）：delete"),
                ({**update_item("a", ["title"], {"title": "节点A"}, {"title": "子"}, "r"), "op": "child"},
                 "不支持的 op（仅允许 update_node）：child"),
                ({**update_item("a", ["title"], {"title": "节点A"}, {"title": "改"}, "r"), "op": "update"},
                 "不支持的 op（仅允许 update_node）：update"),
                ({"op": "update_node", "fields": ["title"], "original": {"title": "节点A"}, "suggested": {"title": "y"}, "reason": "r"},
                 "缺少有效的 targetId"),
                ({"op": "update_node", "targetId": "   ", "fields": ["title"], "original": {"title": "节点A"}, "suggested": {"title": "y"}, "reason": "r"},
                 "缺少有效的 targetId"),
                (update_item("ghost", ["title"], {"title": "ghost"}, {"title": "y"}, "r"),
                 "目标节点不在本轮知识上下文有效范围内或不存在：ghost"),
                ({"op": "update_node", "targetId": "a", "original": {"title": "节点A"}, "suggested": {"title": "y"}, "reason": "r"},
                 "fields 必须是非空数组"),
                (update_item("a", [], {}, {}, "r"), "fields 不能为空"),
                ({**update_item("a", ["title"], {"title": "节点A"}, {"title": "y"}, "r"), "fields": "title"},
                 "fields 必须是非空数组"),
                (update_item("a", [5], {5: "节点A"}, {5: "y"}, "r"), "fields 只能包含字符串"),
                (update_item("a", ["title", "body"], {"title": "节点A", "body": "x"}, {"title": "y", "body": "z"}, "r"),
                 "fields 包含不支持的字段（仅允许 title / note / tags）：body"),
                (update_item("a", ["title", "title"], {"title": "节点A"}, {"title": "y"}, "r"), "fields 不能包含重复字段"),
                ({k: v for k, v in update_item("a", ["title"], {"title": "节点A"}, {"title": "y"}, "r").items() if k != "original"},
                 "original 必须是对象"),
                (update_item("a", ["title", "note"], {"title": "节点A"}, {"title": "y", "note": "n"}, "r"),
                 "original 的键集合必须与 fields 完全一致"),
                (update_item("a", ["title"], {"title": "节点A", "note": "A 的备注"}, {"title": "y"}, "r"),
                 "original 的键集合必须与 fields 完全一致"),
                (update_item("a", ["title"], {"title": 5}, {"title": "y"}, "r"), "original.title 必须是字符串"),
                (update_item("b", ["tags"], {"tags": "t1"}, {"tags": ["x"]}, "r"), "original.tags 必须是字符串数组"),
            ]
            start_update(page, "mixed", valid_updates + [p for p, _ in blocked_a], cue="混合更新提案")
            ps = props_state(page)
            cards = ps["cards"]
            check(
                "mixed update response keeps exactly 4 valid proposals as reviewable pending cards",
                len(cards) == 4 and all(c["status"] == "待审核" and c["op"] == "更新节点" for c in cards)
                and ps["nextDisabled"] and ps["emptyShown"] is False,
                [(c["op"], c["status"]) for c in cards],
            )
            check(
                "valid updates normalize suggested values and cap reason at 300 chars in review",
                cards[0]["fields"] == ["title", "note"] and cards[0]["title"] == "有效更新一" and cards[0]["note"] == "第一行\n第二行"
                and cards[0]["diffs"]["title"]["after"] == "有效更新一" and cards[0]["diffs"]["note"]["after"] == "第一行\n第二行"
                and cards[1]["fields"] == ["tags"] and cards[1]["tags"] == "T1, " + "x" * 40 + ", T2"
                and cards[1]["diffs"]["tags"]["after"] == "T1、" + "x" * 40 + "、T2"
                and cards[2]["fields"] == ["note"] and cards[2]["diffs"]["note"]["after"] == "（空）"
                and cards[3]["fields"] == ["title"] and cards[3]["reason"] == "理由：" + "r" * 299 + "…"
                and len(cards[3]["reason"]) == 3 + 300,
                (cards[0], cards[1], cards[3]["reason"]),
            )
            blocked_texts = ps["blocked"]
            mismatch_a = [(i, exp) for i, exp in enumerate(e for _, e in blocked_a) if i >= len(blocked_texts) or exp not in blocked_texts[i]]
            check(
                "every illegal update proposal is blocked in order with a specific reason and listed separately",
                len(blocked_texts) == len(blocked_a) and not mismatch_a and ps["blockedShown"]
                and ps["blockedTitle"] == "已拦截 20 条非法更新提案（不可审核、不会执行）",
                (len(blocked_texts), mismatch_a, ps["blockedTitle"]),
            )
            check(
                "blocked update items expose no review inputs or action buttons",
                page.evaluate("() => document.querySelectorAll('#cpProposalBlocked input, #cpProposalBlocked textarea, #cpProposalBlocked button, #cpProposalBlocked select').length") == 0,
            )
            check(
                "update review meta/summary reflect valid/pending/blocked counts and next stays disabled",
                ps["meta"].endswith("可审核 4 条更新 · 已接受 0 条 · 已拦截 20 条")
                and ps["summary"] == "共 4 条可审核更新提案 · 已接受 0 · 已拒绝 0 · 待审核 4 · 已拦截 20 条非法提案。请至少接受一条有效提案后再进入最终确认。"
                and data(page) == orig_val,
                (ps["meta"], ps["summary"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            blocked_b = [
                (update_item("b", ["tags"], {"tags": ["t1", 5]}, {"tags": ["x"]}, "r"), "original.tags 必须是字符串数组"),
                (update_item("a", ["title"], {"title": "节点X"}, {"title": "y"}, "r"), "original.title 与目标节点当前内容不一致"),
                (update_item("a", ["note"], {"note": "错备注"}, {"note": "y"}, "r"), "original.note 与目标节点当前内容不一致"),
                (update_item("a", ["tags"], {"tags": ["wrong"]}, {"tags": ["x"]}, "r"), "original.tags 与目标节点当前内容不一致"),
                ({k: v for k, v in update_item("a", ["title"], {"title": "节点A"}, {"title": "y"}, "r").items() if k != "suggested"}, "suggested 必须是对象"),
                (update_item("a", ["title"], {"title": "节点A"}, [], "r"), "suggested 必须是对象"),
                (update_item("a", ["title", "note"], {"title": "节点A", "note": "A 的备注"}, {"title": "y"}, "r"), "suggested 的键集合必须与 fields 完全一致"),
                (update_item("a", ["title"], {"title": "节点A"}, {"title": "y", "note": "n"}, "r"), "suggested 的键集合必须与 fields 完全一致"),
                (update_item("a", ["title"], {"title": "节点A"}, {"title": 5}, "r"), "suggested.title 必须是字符串"),
                (update_item("a", ["title"], {"title": "节点A"}, {"title": "   "}, "r"), "suggested.title 不能为空"),
                (update_item("a", ["note"], {"note": "A 的备注"}, {"note": 5}, "r"), "suggested.note 必须是字符串"),
                (update_item("b", ["tags"], {"tags": []}, {"tags": "tag"}, "r"), "suggested.tags 必须是字符串数组"),
                (update_item("b", ["tags"], {"tags": []}, {"tags": ["ok", 5]}, "r"), "suggested.tags 必须是字符串数组"),
                (update_item("a", ["title", "note"], {"title": "节点A", "note": "A 的备注"}, {"title": "节点A ", "note": "A 的备注 "}, "r"),
                 "建议值与目标节点当前内容完全相同"),
                ({k: v for k, v in update_item("a", ["title"], {"title": "节点A"}, {"title": "y"}, "r").items() if k != "reason"},
                 "reason 必须是字符串且不能为空"),
                (update_item("a", ["title"], {"title": "节点A"}, {"title": "y"}, 5), "reason 必须是字符串且不能为空"),
                (update_item("a", ["title"], {"title": "节点A"}, {"title": "y"}, "   "), "reason 不能为空"),
                ({"targetId": "a", "fields": ["title"], "original": {"title": "节点A"}, "suggested": {"title": "y"}, "reason": "r"},
                 "不支持的 op（仅允许 update_node）"),
            ]
            start_update(page, "allbad", [p for p, _ in blocked_b], cue="全部非法更新")
            ps = props_state(page)
            m_bad = messages(page)[-1]
            mismatch_b = [(i, exp) for i, exp in enumerate(e for _, e in blocked_b) if i >= len(ps["blocked"]) or exp not in ps["blocked"][i]]
            check(
                "all-invalid update batch blocks every invalid payload with matching reason and empty review state",
                len(ps["cards"]) == 0 and ps["emptyShown"]
                and "没有可审核的有效更新节点提案" in ps["emptyText"]
                and len(ps["blocked"]) == len(blocked_b) and not mismatch_b and ps["blockedShown"]
                and ps["blockedTitle"] == f"已拦截 {len(blocked_b)} 条非法更新提案（不可审核、不会执行）"
                and ps["nextDisabled"] and ps["summary"] == f"共 0 条可审核更新提案 · 已接受 0 · 已拒绝 0 · 待审核 0 · 已拦截 {len(blocked_b)} 条非法提案。没有可审核的有效更新提案，只能放弃本批次。"
                and m_bad["bubble"] == f"已拦截 {len(blocked_b)} 条非法更新提案。没有可审核的有效提案，知识库未修改。"
                and data(page) == orig_val,
                (len(ps["blocked"]), mismatch_b, ps["blockedTitle"], ps["summary"], m_bad),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            # Top-level extra field / missing proposals array block the entire response.
            start_update(page, "topextra", raw=proposal_text(valid_updates, top={"delete": ["a"]}))
            ps = props_state(page)
            m = messages(page)[-1]
            check(
                "top-level extra fields block the entire update response with no review cards",
                len(ps["cards"]) == 0 and ps["emptyShown"] and len(ps["blocked"]) == 1
                and "顶层包含不允许的字段（仅允许 proposals）：delete" in ps["blocked"][0]
                and ps["blockedTitle"] == "已拦截 1 条非法更新提案（不可审核、不会执行）" and ps["nextDisabled"]
                and ps["summary"].endswith("没有可审核的有效更新提案，只能放弃本批次。")
                and m["bubble"] == "已拦截 1 条非法更新提案。没有可审核的有效提案，知识库未修改。"
                and data(page) == orig_val,
                (ps, m),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            start_update(page, "noprops", raw="{}")
            ps = props_state(page)
            check(
                "missing proposals array in update response is blocked with a clear reason",
                len(ps["cards"]) == 0 and ps["emptyShown"] and len(ps["blocked"]) == 1
                and "缺少 proposals 数组，响应必须为" in ps["blocked"][0] and ps["nextDisabled"] and data(page) == orig_val,
                ps,
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            # Out-of-context target (single-node context on a excludes c).
            page.evaluate("() => MindCanvas.select('a')")
            page.wait_for_timeout(180)
            start_update(page, "oob", [update_item("c", ["title"], {"title": "节点C"}, {"title": "节点C2"}, "越界")], cue="越界目标")
            ps = props_state(page)
            check(
                "an update target outside the current context snapshot is blocked (single-node context on a excludes c)",
                len(ps["cards"]) == 0 and len(ps["blocked"]) == 1
                and "目标节点不在本轮知识上下文有效范围内或不存在：c" in ps["blocked"][0]
                and ps["nextDisabled"] and data(page) == orig_val,
                ps["blocked"],
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Raw count cap 30, valid count cap 10, omitted marker.
            orig_lim = load_fixture(page)
            many_updates = [update_item("a", ["title"], {"title": "节点A"}, {"title": f"P{i}"}, "上限测试") for i in range(1, 36)]
            start_update(page, "limits", many_updates, cue="更新上限")
            ps = props_state(page)
            m = messages(page)[-1]
            check(
                "only the first 30 raw update proposals are processed, valid cap is 10 and extra 5 are omitted",
                len(ps["cards"]) == 10 and [c["title"] for c in ps["cards"]] == [f"P{i}" for i in range(1, 11)]
                and len(ps["blocked"]) == 20 and all("有效提案超过单次上限 10 条，已拦截。" in b for b in ps["blocked"])
                and "P11" not in json.dumps(ps["cards"], ensure_ascii=False)
                and ps["blockedTitle"] == "已拦截 20 条非法更新提案（不可审核、不会执行）" and ps["nextDisabled"]
                and m["bubble"] == "已生成 10 条待审核更新提案，已拦截 20 条非法更新提案，已省略 5 条超出处理上限的提案。请在审核页逐项核对修改前后差异并接受或拒绝；接受不等于执行，最终确认前不会修改知识库。"
                and data(page) == orig_lim,
                (len(ps["cards"]), len(ps["blocked"]), m["bubble"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Blocked raw redaction + XSS literal text.
            blocked_redact_item = {**update_item("a", ["title"], {"title": "节点A"}, {"title": '<img src=x onerror="window.__xss=1">'}, "r"), "apiKey": SECRET}
            start_update(page, "xssblocked", [blocked_redact_item])
            ps = props_state(page)
            blocked_dom = page.evaluate(
                """() => ({img: document.querySelectorAll('#cpProposalBlocked img, #cpProposalBlocked script, #cpProposalBlocked b').length,
                    xss: window.__xss ?? null})"""
            )
            check(
                "blocked update payload is redacted and rendered as literal text (no injected nodes, no key)",
                len(ps["blocked"]) == 1 and "[已隐藏]" in ps["blocked"][0] and SECRET not in "\n".join(ps["blocked"])
                and "apiKey" in ps["blocked"][0]
                and "<img src=x onerror=" in ps["blocked"][0] and "window.__xss=1" in ps["blocked"][0]
                and blocked_dom == {"img": 0, "xss": None},
                (ps["blocked"], blocked_dom),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(110)

            # Valid suggested values containing HTML and the API key: redacted + literal in review/confirm/write.
            orig_xss = load_fixture(page)
            xss_title = '<img src=x onerror="window.__xss=2"> ' + SECRET
            xss_note = "<script>window.__xss=3</script>\n**粗体** " + SECRET
            xss_expected_title = '<img src=x onerror="window.__xss=2"> [已隐藏]'
            xss_expected_note = "<script>window.__xss=3</script>\n**粗体** [已隐藏]"
            start_update(page, "xssvalid", [update_item(
                "c", ["title", "note", "tags"],
                {"title": "节点C", "note": "", "tags": []},
                {"title": xss_title, "note": xss_note, "tags": ["<b>tag</b>", SECRET]},
                "说明 " + SECRET,
            )])
            ps = props_state(page)
            c0 = ps["cards"][0]
            dom_review = page.evaluate(
                """() => ({bad: document.querySelectorAll('#cpProposalView img, #cpProposalView script, #cpProposalView b').length, xss: window.__xss ?? null})"""
            )
            check(
                "valid update suggested values and reason are redacted and rendered as literal text in review",
                len(ps["cards"]) == 1 and c0["title"] == xss_expected_title and c0["note"] == xss_expected_note
                and c0["tags"] == "<b>tag</b>, [已隐藏]" and c0["reason"] == "理由：说明 [已隐藏]"
                and c0["diffs"]["title"]["after"] == xss_expected_title and c0["diffs"]["note"]["after"] == xss_expected_note
                and c0["diffs"]["tags"]["after"] == "<b>tag</b>、[已隐藏]"
                and SECRET not in json.dumps(ps, ensure_ascii=False) and dom_review == {"bad": 0, "xss": None}
                and data(page) == orig_xss,
                (c0, dom_review),
            )
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            dom_confirm = page.evaluate(
                """() => ({bad: document.querySelectorAll('#cpConfirmView img, #cpConfirmView script, #cpConfirmView b').length, xss: window.__xss ?? null})"""
            )
            check(
                "malicious/redacted update values stay literal text in the final confirm view",
                len(cs["items"]) == 1 and xss_expected_title in cs["items"][0] and "<script>window.__xss=3</script>" in cs["items"][0]
                and "理由：说明 [已隐藏]" in cs["items"][0] and SECRET not in json.dumps(cs, ensure_ascii=False)
                and dom_confirm == {"bad": 0, "xss": None} and data(page) == orig_xss,
                (cs["items"], dom_confirm),
            )
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(340)
            after_xss = data(page)
            c_xss = find_node(after_xss, "c")
            dom_after = page.evaluate(
                """() => ({bad: document.querySelectorAll('#svg img, #svg script, #cpMessages img, #cpMessages script, #cpMessages b').length, xss: window.__xss ?? null})"""
            )
            check(
                "confirmed update stores HTML-like/redacted text literally with no active DOM and never leaks the key",
                c_xss.get("text") == xss_expected_title and c_xss.get("note") == xss_expected_note
                and c_xss.get("tags") == ["<b>tag</b>", "[已隐藏]"]
                and SECRET not in json.dumps(after_xss, ensure_ascii=False)
                and dom_after == {"bad": 0, "xss": None}
                and notices(page)[-1].startswith("已写入 1 项节点更新变更"),
                (c_xss, dom_after),
            )

            # ==================================================================
            # 5. Update errors, stop generation & secret safety
            # ==================================================================
            print("\n== 5. update proposal errors, stop generation & secret safety ==")
            orig_err = load_fixture(page)
            notices_before_5 = len(notices(page))
            enter_update_mode(page)
            error_cases = [
                ("errparse", {"kind": "sse", "content": "这不是 JSON 内容"}, ["更新提案响应解析失败", "未创建审核批次，知识库未修改。"]),
                ("errarray", {"kind": "sse", "content": "[]"}, ["响应必须是 JSON 对象（仅允许 proposals 字段）"]),
                ("errnull", {"kind": "sse", "content": "null"}, ["响应必须是 JSON 对象（仅允许 proposals 字段）"]),
                ("errmalformed", {"kind": "sse", "content": '{"proposals":[{"op":"update_node"'}, ["更新提案响应解析失败", "未创建审核批次"]),
                ("err401", {"kind": "http", "status": 401, "payload": {"error": {"message": "invalid api key {AUTH_KEY}", "type": "authentication_error"}}}, ["鉴权失败（HTTP 401）", "[已隐藏]"]),
                ("errnonsse", {"kind": "non-sse", "content": '{"proposals":[]}'}, ["服务未返回 SSE 流"]),
                ("errsse", {"kind": "sse-error", "message": "upstream exploded while using " + SECRET}, ["服务端错误", "upstream exploded", "[已隐藏]"]),
                ("errnodone", {"kind": "nodone", "content": '{"proposals":[]}'}, ["流式响应意外中断：未收到 [DONE] 结束标记"]),
                ("errempty", {"kind": "empty"}, ["服务返回了空响应"]),
            ]
            all_err_ok = True
            for key, spec, expects in error_cases:
                n0 = send_update_custom(page, key, spec)
                m = wait_turn(page, n0)
                st = view_state(page)
                orb = poll(lambda: page.evaluate("() => document.querySelector('#copilotOrb').dataset.state"), lambda v: v == "error", f"orb error for update {key}", timeout=2.0)
                good = (
                    m["error"] and m["bubble"] == "提案生成失败" and all(e in m["meta"] for e in expects) and SECRET not in m["meta"]
                    and orb == "error" and st["chat"] and not st["proposal"] and not st["confirm"]
                    and st["updText"] == "退出更新模式" and st["updPressed"] == "true" and st["hint"] == "更新提案模式 · 确认后才写入"
                    and data(page) == orig_err
                )
                if not good:
                    all_err_ok = False
                check(f"update error case {key}: error bubble, redacted reason, orb error, no batch, no write", good, (m, st, orb))
            check(
                "HTTP 401 update request still used Bearer auth to the configured endpoint",
                last_post().get("authorization") == "Bearer " + SECRET, last_post().get("authorization"),
            )
            check(
                "all update error turns render as error rows, keep update mode and create no batch/write/notice",
                page.evaluate("() => document.querySelectorAll('#cpMessages .cp-msg.error').length") == len(error_cases)
                and len(notices(page)) == notices_before_5 and data(page) == orig_err
                and view_state(page)["updText"] == "退出更新模式",
            )

            # User stop during a slow update stream.
            n0 = send_update_custom(page, "stop", {
                "kind": "slow",
                "first": '{"proposals":[{"op":"update_node","targetId":"a","fields":["title"],',
                "second": '"original":{"title":"节点A"},"suggested":{"title":"停止更新"},"reason":"r"}]}',
                "wait": 2.2,
            })
            poll(lambda: page.locator("#cpStop").is_visible(), bool, "stop button visible during slow update stream", timeout=4.0)
            page.locator("#cpStop").click()
            m = wait_turn(page, n0)
            st = view_state(page)
            orb = page.evaluate("() => document.querySelector('#copilotOrb').dataset.state")
            check(
                "stopping an update stream marks the bubble stopped, keeps update mode, creates no batch and writes nothing",
                not m["error"] and m["bubble"].strip() == "已停止生成" and m["meta"] == "已停止生成" and orb == "idle"
                and st["chat"] and not st["proposal"] and st["updText"] == "退出更新模式" and st["updPressed"] == "true"
                and data(page) == orig_err and len(notices(page)) == notices_before_5,
                (m, st, orb),
            )
            page.locator("#cpUpdateProposalBtn").click()
            page.wait_for_timeout(90)
            check(
                "update mode can be exited cleanly after errors and stop",
                view_state(page)["updPressed"] == "false" and view_state(page)["hint"] == "只读上下文 · 不修改导图",
                view_state(page),
            )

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
            # 6. Target-change protection, stale latching, atomic blocking, rollback
            # ==================================================================
            print("\n== 6. target-change protection, stale latching, atomic blocking & rollback ==")
            orig = load_fixture(page)
            notices_before_stale = len(notices(page))

            # 6a. Title changed while on confirm page.
            start_update(page, "stale-title", [update_item("a", ["title"], {"title": "节点A"}, {"title": "会被阻止的标题"}, "r")])
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check("stale-title update setup: confirm ready before target changes", view_state(page)["confirm"] and not cs["applyDisabled"] and len(cs["items"]) == 1)
            edit_node_title(page, "a", "节点A 已修改")
            page.wait_for_timeout(200)
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(120)
            cs = confirm_state(page)
            check(
                "changing the target title on update confirm validates live, latches stale and disables apply",
                cs["warnShown"] and "本批次已失效" in cs["warn"] and "目标节点的标题已发生变化" in cs["warn"]
                and cs["applyDisabled"] and cs["meta"].endswith("将原子写入 0 项节点更新")
                and cs["emptyShown"] and "没有可写入的变更" in cs["emptyText"]
                and find_node(data(page), "a")["text"] == "节点A 已修改",
                cs,
            )
            page.evaluate("() => document.querySelector('#cpConfirmApply').click()")
            page.wait_for_timeout(160)
            d = data(page)
            check(
                "clicking apply on a stale update confirm page writes nothing (title edit only, proposal not applied)",
                find_node(d, "a")["text"] == "节点A 已修改" and find_node(d, "a").get("note") == "A 的备注"
                and find_node(d, "a").get("tags") == ["t1"] and find_node(d, "a").get("customKeep") == "keep-me"
                and child_ids(find_node(d, "a")) == ["a1", "a2"] and len(notices(page)) == notices_before_stale,
                find_node(d, "a"),
            )
            page.locator("#cpConfirmBack").click()
            page.wait_for_timeout(130)
            ps = props_state(page)
            c0 = ps["cards"][0]
            check(
                "returning to update review shows latched stale card with disabled inputs/actions and reason warning",
                "stale" in c0["cls"] and c0["status"] == "已失效" and c0["disabled"] and all(b["disabled"] for b in c0["buttons"])
                and "目标节点的标题已发生变化" in c0["staleText"] and ps["warnShown"] and "已锁存为失效" in ps["warn"] and ps["nextDisabled"],
                (c0, ps["warn"]),
            )
            undo_once(page)
            page.wait_for_timeout(160)
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(100)
            ps2 = props_state(page)
            check(
                "undoing the target edit restores the title but the update batch remains latched stale",
                find_node(data(page), "a")["text"] == "节点A" and "stale" in ps2["cards"][0]["cls"]
                and ps2["warnShown"] and ps2["nextDisabled"],
                (find_node(data(page), "a")["text"], ps2["cards"][0]["cls"], ps2["warn"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(130)
            check(
                "cancelling a stale update batch restores read-only mode and adds no notice",
                view_state(page)["hint"] == "只读上下文 · 不修改导图" and view_state(page)["updPressed"] == "false"
                and len(notices(page)) == notices_before_stale,
                view_state(page),
            )

            # 6b. Same-length note edit while on confirm page (doc signature unchanged).
            load_fixture(page)
            start_update(page, "stale-note", [update_item("a", ["title"], {"title": "节点A"}, {"title": "正文变化阻止"}, "r")])
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            before_note_edit = data(page)
            sig_before = base.doc_signature(before_note_edit)
            set_node_note(page, "a", "B 的备注")
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(160)
            after_note_edit = data(page)
            cs = confirm_state(page)
            check(
                "same-length target note edit invalidates update batch via snapshot comparison despite unchanged doc signature",
                base.doc_signature(after_note_edit) == sig_before
                and find_node(after_note_edit, "a").get("note") == "B 的备注"
                and cs["warnShown"] and "目标节点的正文已发生变化" in cs["warn"] and cs["applyDisabled"]
                and cs["meta"].endswith("将原子写入 0 项节点更新") and cs["emptyShown"],
                (sig_before, base.doc_signature(after_note_edit), cs["warn"]),
            )
            page.evaluate("() => document.querySelector('#cpConfirmApply').click()")
            page.wait_for_timeout(140)
            d = data(page)
            check(
                "blocked same-length note update writes nothing and leaves the edited note intact",
                find_node(d, "a")["text"] == "节点A" and find_node(d, "a").get("note") == "B 的备注",
                find_node(d, "a"),
            )
            page.locator("#cpConfirmCancel").click()
            page.wait_for_timeout(130)

            # 6c. Target tags edit latches stale in review.
            load_fixture(page)
            start_update(page, "stale-tags", [update_item("a", ["note"], {"note": "A 的备注"}, {"note": "标签变化阻止"}, "r")])
            click_prop(page, 0, "accept")
            set_node_tags(page, "a", "t2")
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(160)
            ps = props_state(page)
            check(
                "changing target tags latches update card stale with tag reason and blocks review/next",
                "stale" in ps["cards"][0]["cls"] and "目标节点的标签已发生变化" in ps["cards"][0]["staleText"]
                and ps["warnShown"] and ps["nextDisabled"] and find_node(data(page), "a").get("tags") == ["t2"]
                and find_node(data(page), "a").get("note") == "A 的备注",
                (ps["cards"][0], ps["warn"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # 6d. Target deleted, undo cannot unlatch.
            load_fixture(page)
            start_update(page, "stale-delete", [update_item("c", ["title"], {"title": "节点C"}, {"title": "删除阻止"}, "r")])
            click_prop(page, 0, "accept")
            delete_node_via_keyboard(page, "c")
            ps = props_state(page)
            check(
                "deleting the update target latches stale with target-missing reason",
                "stale" in ps["cards"][0]["cls"] and "目标节点已不存在（可能已被删除或撤销）" in ps["cards"][0]["staleText"]
                and ps["warnShown"] and ps["nextDisabled"],
                ps["cards"][0],
            )
            undo_once(page)
            page.wait_for_timeout(180)
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(100)
            ps = props_state(page)
            check(
                "undoing target deletion restores the node but keeps the update batch latched stale",
                find_node(data(page), "c") is not None and "stale" in ps["cards"][0]["cls"]
                and "目标节点已不存在" in ps["cards"][0]["staleText"] and ps["nextDisabled"],
                (find_node(data(page), "c"), ps["cards"][0]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # 6e. Document replaced / reloaded.
            orig_epoch = load_fixture(page)
            start_update(page, "stale-epoch", [
                update_item("a", ["title"], {"title": "节点A"}, {"title": "文档替换阻止一"}, "r1"),
                update_item("b", ["note"], {"note": ""}, {"note": "文档替换阻止二"}, "r2"),
            ])
            click_prop(page, 0, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(120)
            # Return to review after loading is not required: load while confirm open is also covered.
            page.evaluate("(d) => MindCanvas.load(d)", FIXTURE)
            page.wait_for_timeout(320)
            st = view_state(page)
            cs = confirm_state(page)
            check(
                "reloading/replacing the document invalidates every update item with epoch reason and blocks writing",
                st["confirm"] and cs["warnShown"] and "当前文档已重新加载或被替换" in cs["warn"]
                and cs["applyDisabled"] and cs["meta"].endswith("将原子写入 0 项节点更新") and cs["emptyShown"]
                and data(page) == orig_epoch,
                (st, cs),
            )
            page.locator("#cpConfirmBack").click()
            page.wait_for_timeout(130)
            ps = props_state(page)
            check(
                "update review after document replacement shows all items stale with epoch reason",
                view_state(page)["proposal"] and len(ps["cards"]) == 2
                and all("stale" in c["cls"] and c["status"] == "已失效" and c["disabled"] for c in ps["cards"])
                and all("当前文档已重新加载或被替换" in c["staleText"] for c in ps["cards"])
                and ps["warnShown"] and ps["nextDisabled"],
                ps["cards"],
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # 6f. Update intentionally ignores child/parent/sibling structure changes.
            orig_struct = load_fixture(page)
            start_update(page, "struct-ignore", [
                update_item("a", ["title"], {"title": "节点A"}, {"title": "结构变化后仍更新A"}, "r1"),
                update_item("b", ["title"], {"title": "节点B"}, {"title": "结构变化后仍更新B"}, "r2"),
            ], cue="结构变化忽略")
            click_prop(page, 0, "accept")
            click_prop(page, 1, "accept")
            add_child_via_keyboard(page, "a", "结构新增子节点")
            add_sibling_via_keyboard(page, "b", "结构新增同级")
            page.wait_for_timeout(180)
            ps = props_state(page)
            check(
                "child-list and sibling-list changes do not stale update proposals (unlike add-node proposals)",
                len(ps["cards"]) == 2 and all(c["status"] == "已接受" and "stale" not in c["cls"] and c["error"] == "" for c in ps["cards"])
                and not ps["warnShown"] and ps["nextDisabled"] is False and ps["nextText"] == "下一步：最终确认（2 项）",
                (ps["cards"], ps["warn"], ps["nextText"]),
            )
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check("update confirm stays ready after structural edits around targets",
                  len(cs["items"]) == 2 and not cs["applyDisabled"] and cs["applyText"] == "确认写入（2 项）", cs)
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(360)
            after_struct = data(page)
            a_s = find_node(after_struct, "a")
            b_s = find_node(after_struct, "b")
            root_s = find_node(after_struct, "root")
            check(
                "apply updates target fields after structural edits and preserves the new child/sibling and relations",
                a_s["text"] == "结构变化后仍更新A" and [c.get("text") for c in a_s["children"]] == ["A1", "A2 已有备注", "结构新增子节点"]
                and b_s["text"] == "结构变化后仍更新B"
                and any(c.get("text") == "结构新增同级" for c in root_s["children"]) and len(root_s["children"]) == 4
                and after_struct.get("relations") == orig_struct.get("relations")
                and notices(page)[-1].startswith("已写入 2 项节点更新变更"),
                (a_s, b_s, [c.get("text") for c in root_s["children"]]),
            )
            undo_once(page)
            undo_after_struct = data(page)
            check(
                "single undo reverts only the update batch and leaves structural edits intact",
                find_node(undo_after_struct, "a")["text"] == "节点A" and find_node(undo_after_struct, "b")["text"] == "节点B"
                and [c.get("text") for c in find_node(undo_after_struct, "a")["children"]] == ["A1", "A2 已有备注", "结构新增子节点"]
                and any(c.get("text") == "结构新增同级" for c in find_node(undo_after_struct, "root")["children"]),
                (find_node(undo_after_struct, "a"), find_node(undo_after_struct, "b")),
            )
            redo_once(page)
            check("redo restores the structural-change update batch exactly", data(page) == after_struct, state(page))

            # 6g. Rejected target change does not latch the whole batch.
            orig_rej = load_fixture(page)
            start_update(page, "rejectstale", [
                update_item("a", ["title"], {"title": "节点A"}, {"title": "保留可写更新"}, "r1"),
                update_item("c", ["title"], {"title": "节点C"}, {"title": "被拒绝更新"}, "r2"),
            ], cue="拒绝项失效隔离")
            click_prop(page, 0, "accept")
            click_prop(page, 1, "reject")
            edit_node_title(page, "c", "节点C 已改名")
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(160)
            ps = props_state(page)
            check(
                "editing a rejected update target marks only that rejected item stale without latching the batch",
                "stale" in ps["cards"][1]["cls"] and ps["cards"][1]["status"] == "已失效"
                and "目标节点的标题已发生变化" in ps["cards"][1]["staleText"]
                and "stale" not in ps["cards"][0]["cls"] and ps["cards"][0]["status"] == "已接受"
                and not ps["warnShown"] and ps["nextDisabled"] is False and ps["nextText"] == "下一步：最终确认（1 项）",
                (ps["cards"], ps["warn"], ps["nextText"]),
            )
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check(
                "confirm view keeps only the unaffected accepted update and allows apply",
                view_state(page)["confirm"] and len(cs["items"]) == 1 and "保留可写更新" in cs["items"][0]
                and not cs["applyDisabled"] and cs["applyText"] == "确认写入（1 项）"
                and "不执行：1 项已拒绝。" in cs["summary"],
                cs,
            )
            notices_before_rej_apply = len(notices(page))
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(340)
            after_rej = data(page)
            check(
                "apply writes only the unaffected accepted update; rejected target keeps its edit and is not updated",
                find_node(after_rej, "a")["text"] == "保留可写更新"
                and find_node(after_rej, "c")["text"] == "节点C 已改名"
                and "note" not in find_node(after_rej, "c") and "tags" not in find_node(after_rej, "c")
                and len(notices(page)) == notices_before_rej_apply + 1
                and "已写入 1 项节点更新变更" in notices(page)[-1],
                (find_node(after_rej, "a"), find_node(after_rej, "c")),
            )

            # 6h. Atomic batch blocking: another accepted target changes -> no partial write.
            orig_block = load_fixture(page)
            start_update(page, "atomic-block", [
                update_item("a", ["title"], {"title": "节点A"}, {"title": "不应写入A"}, "r1"),
                update_item("b", ["note"], {"note": ""}, {"note": "不应写入B"}, "r2"),
            ], cue="原子阻止")
            click_prop(page, 0, "accept")
            click_prop(page, 1, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            cs = confirm_state(page)
            check("atomic-block confirm ready with 2 accepted updates before target changes",
                  not cs["applyDisabled"] and cs["applyText"] == "确认写入（2 项）" and len(cs["items"]) == 2 and data(page) == orig_block, cs)
            notices_before_block = len(notices(page))
            edit_node_title(page, "b", "节点B 已修改")
            page.evaluate("() => MindCanvas.select('root')")
            page.wait_for_timeout(160)
            cs = confirm_state(page)
            check(
                "one accepted target changing on confirm latches the whole update batch stale and disables apply",
                cs["warnShown"] and "本批次已失效" in cs["warn"] and "目标节点的标题已发生变化" in cs["warn"]
                and cs["applyDisabled"] and cs["meta"].endswith("将原子写入 0 项节点更新") and cs["emptyShown"]
                and "没有可写入的变更" in cs["emptyText"],
                cs,
            )
            page.evaluate("() => document.querySelector('#cpConfirmApply').click()")
            page.wait_for_timeout(160)
            after_block = data(page)
            check(
                "atomic blocking writes neither accepted item (no partial update to the unaffected target)",
                find_node(after_block, "a")["text"] == "节点A" and find_node(after_block, "a").get("note") == "A 的备注"
                and find_node(after_block, "a").get("tags") == ["t1"]
                and find_node(after_block, "b")["text"] == "节点B 已修改" and "note" not in find_node(after_block, "b")
                and len(notices(page)) == notices_before_block
                and after_block.get("relations") == orig_block.get("relations"),
                (find_node(after_block, "a"), find_node(after_block, "b"), len(notices(page))),
            )
            page.locator("#cpConfirmBack").click()
            page.wait_for_timeout(130)
            ps = props_state(page)
            check(
                "returning to update review after atomic block shows stale latched cards and disabled next",
                len(ps["cards"]) == 2 and all("stale" in c["cls"] and c["status"] == "已失效" and c["disabled"] for c in ps["cards"])
                and ps["warnShown"] and ps["nextDisabled"],
                ps["cards"],
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # 6i. Commit failure rolls back all mutations and records no history.
            # Change node c so the clean loaded document differs from the latest
            # auto snapshot (the fixture), ensuring a fresh pre-write snapshot.
            rb_doc = json.loads(json.dumps(FIXTURE))
            find_node(rb_doc, "c")["note"] = "节点C 回滚测试状态"
            orig_rb = load_fixture(page, rb_doc)
            start_update(page, "rollback", [
                update_item("a", ["title"], {"title": "节点A"}, {"title": "回滚标题A"}, "r1"),
                update_item("b", ["note"], {"note": ""}, {"note": "回滚备注B"}, "r2"),
            ], cue="回滚")
            click_prop(page, 0, "accept")
            click_prop(page, 1, "accept")
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(140)
            notices_before_rb = len(notices(page))
            versions_before_rb = page.evaluate(
                "async () => { await MindCanvas.versions.flush(); return await MindCanvas.versions.list(); }"
            )
            versions_before_rb_ids = {v["id"] for v in versions_before_rb}
            rb = page.evaluate(
                """() => {
                    const orig = JSON.stringify;
                    JSON.stringify = function(v, r, s) {
                        if (v && typeof v === 'object' && v.format === 'mindcanvas' && v.root && v.root.id === 'root') throw new Error('模拟写入失败');
                        return orig.call(JSON, v, r, s);
                    };
                    try { document.querySelector('#cpConfirmApply').click(); }
                    finally { JSON.stringify = orig; }
                    const t = document.querySelector('#toast');
                    return {toast: t.textContent, toastErr: t.classList.contains('err'), notices: document.querySelectorAll('#cpMessages .cp-notice').length};
                }"""
            )
            after_rb = data(page)
            cs_after_rb = confirm_state(page)
            check(
                "commit failure rolls back every target update, shows an error toast and adds no notice/history state",
                after_rb == orig_rb and rb["notices"] == notices_before_rb
                and rb["toastErr"] is True and "写入节点更新失败，已回滚且未修改知识库" in rb["toast"] and "模拟写入失败" in rb["toast"]
                and state(page)["dirty"] is False and view_state(page)["confirm"]
                and cs_after_rb["applyDisabled"] is False and cs_after_rb["applyText"] == "确认写入（2 项）",
                (after_rb == orig_rb, rb, state(page), cs_after_rb),
            )
            rb_versions_fail = page.evaluate(
                """async (beforeIds) => {
                    await MindCanvas.versions.flush();
                    const list = await MindCanvas.versions.list();
                    const beforeSet = new Set(beforeIds);
                    const added = list.filter(x => !beforeSet.has(x.id));
                    const head = list[0] || null;
                    const full = head && head.source === 'before-copilot-write' ? await MindCanvas.versions.get(head.id) : null;
                    return {added: added.map(x => x.source), headSource: head && head.source, headDoc: full && full.doc};
                }""",
                list(versions_before_rb_ids),
            )
            check(
                "failed Copilot write keeps snapshot history intact and records no before/after write snapshot",
                rb_versions_fail["added"] == []
                and rb_versions_fail["headSource"] == (versions_before_rb[0]["source"] if versions_before_rb else None),
                {"added": rb_versions_fail["added"], "head": rb_versions_fail["headSource"]},
            )
            page.locator("#cpConfirmApply").click()
            page.wait_for_timeout(360)
            after_rb_ok = data(page)
            check(
                "after rollback the same valid batch can be confirmed normally and writes both updates atomically",
                find_node(after_rb_ok, "a")["text"] == "回滚标题A" and find_node(after_rb_ok, "b").get("note") == "回滚备注B"
                and len(notices(page)) == notices_before_rb + 1
                and "已写入 2 项节点更新变更" in notices(page)[-1],
                (find_node(after_rb_ok, "a"), find_node(after_rb_ok, "b")),
            )
            rb_versions_ok = page.evaluate(
                """async (beforeIds) => {
                    await MindCanvas.versions.flush();
                    const list = await MindCanvas.versions.list();
                    const beforeSet = new Set(beforeIds);
                    const added = [];
                    for (const s of list.filter(x => !beforeSet.has(x.id))) {
                        const full = await MindCanvas.versions.get(s.id);
                        added.push({source: s.source, doc: full && full.doc});
                    }
                    return {head: list[0] && list[0].source, added};
                }""",
                list(versions_before_rb_ids),
            )
            check(
                "successful retry after rollback keeps the pre-write snapshot and records an after-write snapshot for the written document",
                rb_versions_ok["head"] == "after-copilot-write"
                and [x["source"] for x in rb_versions_ok["added"]] == ["after-copilot-write", "before-copilot-write"]
                and rb_versions_ok["added"][1]["doc"] == orig_rb
                and rb_versions_ok["added"][0]["doc"] == after_rb_ok,
                {"head": rb_versions_ok["head"], "added": [x["source"] for x in rb_versions_ok["added"]]},
            )
            undo_once(page)
            check("single undo after rollback+apply restores the original document", data(page) == orig_rb and state(page)["dirty"] is False, state(page))
            redo_once(page)
            check("single redo after rollback+apply restores both updates", data(page) == after_rb_ok and state(page)["dirty"] is True, state(page))

            # ==================================================================
            # 7. Keyboard focus flow, dark theme, desktop layout & mobile 390x844
            # ==================================================================
            print("\n== 7. keyboard focus flow, dark theme, desktop layout & mobile 390x844 ==")
            load_fixture(page)
            ensure_panel(page)
            page.locator("#cpUpdateProposalBtn").focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(100)
            st = view_state(page)
            check(
                "keyboard activation (Enter on focused update toggle) enters update mode",
                st["updPressed"] == "true" and st["updText"] == "退出更新模式" and st["hint"] == "更新提案模式 · 确认后才写入",
                st,
            )
            page.locator("#cpUpdateProposalBtn").focus()
            page.keyboard.press("Space")
            page.wait_for_timeout(100)
            st = view_state(page)
            check(
                "keyboard activation (Space on focused update toggle) exits update mode",
                st["updPressed"] == "false" and st["updText"] == "✎ 更新节点提案" and st["hint"] == "只读上下文 · 不修改导图",
                st,
            )

            # Keyboard focus movement in update review.
            orig_focus = load_fixture(page)
            start_update(page, "focusflow", [
                update_item("a", ["title"], {"title": "节点A"}, {"title": "焦点更新一"}, "r1"),
                update_item("b", ["note"], {"note": ""}, {"note": "焦点更新二"}, "r2"),
            ], cue="焦点流程")
            click_prop(page, 0, "accept")
            f_accept = active_el(page)
            check(
                "accepting an update proposal moves focus to the next pending accept button",
                f_accept["idx"] == "1" and f_accept["act"] == "accept", f_accept,
            )
            click_prop(page, 1, "reject")
            f_reject = active_el(page)
            check("rejecting the final pending update proposal focuses the enabled next button",
                  f_reject["id"] == "cpProposalNext", f_reject)
            click_prop(page, 1, "pending")
            f_restore = active_el(page)
            check("restoring a rejected update focuses its accept button",
                  f_restore["idx"] == "1" and f_restore["act"] == "accept", f_restore)
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            start_update(page, "focusempty", [update_item("a", ["title"], {"title": "节点A"}, {"title": "待清空标题"}, "r")], cue="空标题焦点")
            fill_prop(page, 0, "title", "")
            click_prop(page, 0, "accept")
            f_empty = active_el(page)
            ps_empty = props_state(page)
            check(
                "accepting an update with an empty title focuses that card's title input and blocks next",
                f_empty["idx"] == "0" and f_empty["field"] == "title" and ps_empty["nextDisabled"]
                and ps_empty["warnShown"] and "未通过校验" in ps_empty["warn"],
                (f_empty, ps_empty["nextDisabled"], ps_empty["warn"]),
            )
            page.locator("#cpProposalCancel").click()
            page.wait_for_timeout(120)

            # Dark theme + desktop bounds for update review and confirm.
            orig_dark = load_fixture(page)
            start_update(page, "visual", [
                update_item("a", ["title", "note"], {"title": "节点A", "note": "A 的备注"}, {"title": "暗色主题更新A", "note": "暗色主题下的新正文\n第二行"}, "暗色理由一"),
                update_item("b", ["tags"], {"tags": []}, {"tags": ["主题", "M3.2"]}, "暗色理由二"),
            ], cue="暗色主题更新")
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
                    const current = q('#cpProposalList .cp-prop-current'), diff = q('#cpProposalList .cp-prop-diff'), reason = q('#cpProposalList .cp-prop-reason');
                    const banner = q('#cpProposalBanner'), foot = q('#cpProposalView .cp-write-foot'), next = q('#cpProposalNext'), cancel = q('#cpProposalCancel');
                    return {
                        theme: document.documentElement.dataset.theme,
                        cardVar: rs.getPropertyValue('--card').trim(), bgVar: rs.getPropertyValue('--bg').trim(), textVar: rs.getPropertyValue('--text').trim(),
                        panelBg: cs(panel).backgroundColor, panelColor: cs(panel).color, panel: r(panel), pvHidden: pv.hidden, pv: r(pv), body: r(body), list: r(list), foot: r(foot),
                        next: r(next), cancel: r(cancel), nextDisabled: next.disabled, nextText: next.textContent,
                        cardBg: cs(card).backgroundColor, cardColor: cs(card).color, inputBg: cs(input).backgroundColor, inputColor: cs(input).color,
                        currentBg: cs(current).backgroundColor, currentColor: cs(current).color, diffBg: cs(diff).backgroundColor, reasonColor: cs(reason).color,
                        bannerBg: cs(banner).backgroundColor, overlay: cs(pv).backgroundColor,
                        overflow: { panel: panel.scrollWidth - panel.clientWidth, pv: pv.scrollWidth - pv.clientWidth, body: body.scrollWidth - body.clientWidth, list: list.scrollWidth - list.clientWidth, card: card.scrollWidth - card.clientWidth, foot: foot.scrollWidth - foot.clientWidth }
                    };
                }"""
            )
            dvp = {"left": 0, "top": 0, "right": 1400, "bottom": 900}
            check(
                "dark theme variables apply to update cards, current snapshot, diffs, inputs and banners",
                dark["theme"] == "dark" and dark["cardVar"] == "#1c202b" and dark["panelBg"] != "rgba(0, 0, 0, 0)" and dark["panelColor"] != dark["panelBg"]
                and dark["cardBg"] != "rgba(0, 0, 0, 0)" and dark["inputBg"] != "rgba(0, 0, 0, 0)" and dark["inputColor"] != dark["inputBg"]
                and dark["currentBg"] != "rgba(0, 0, 0, 0)" and dark["currentColor"] != dark["currentBg"]
                and dark["diffBg"] != "rgba(0, 0, 0, 0)" and dark["bannerBg"] != "rgba(0, 0, 0, 0)"
                and dark["cardColor"] != dark["cardBg"] and dark["overlay"] == "rgba(0, 0, 0, 0)",
                dark,
            )
            check(
                "dark update review fits inside the panel and desktop viewport with no horizontal overflow",
                not dark["pvHidden"] and inside(dark["panel"], dvp) and inside(dark["pv"], dark["panel"])
                and inside(dark["foot"], dark["panel"]) and inside(dark["next"], dark["panel"]) and inside(dark["cancel"], dark["panel"])
                and inside(dark["next"], dvp) and not dark["nextDisabled"] and dark["nextText"] == "下一步：最终确认（2 项）"
                and all(v <= 1 for v in dark["overflow"].values()),
                dark,
            )
            page.locator("#cpProposalNext").click()
            page.wait_for_timeout(170)
            dark_confirm = page.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const cs = el => getComputedStyle(el);
                    const panel = q('#copilotPanel'), cv = q('#cpConfirmView'), list = q('#cpConfirmList'), body = q('#cpConfirmView .cp-write-body');
                    const apply = q('#cpConfirmApply'), cancel = q('#cpConfirmCancel'), item = q('#cpConfirmList .cp-confirm-item');
                    const diff = q('#cpConfirmList .cp-prop-diff');
                    return {hidden: cv.hidden, title: q('#cpConfirmTitle').textContent, panel: r(panel), view: r(cv), body: r(body), list: r(list), apply: r(apply), cancel: r(cancel),
                        applyDisabled: apply.disabled, applyText: apply.textContent,
                        itemBg: cs(item).backgroundColor, itemColor: cs(item).color, diffBg: cs(diff).backgroundColor,
                        overflow: { view: cv.scrollWidth - cv.clientWidth, body: body.scrollWidth - body.clientWidth, list: list.scrollWidth - list.clientWidth, item: item.scrollWidth - item.clientWidth }};
                }"""
            )
            check(
                "dark update confirm view fits the panel/viewport with 2 items, diff blocks and enabled apply",
                not dark_confirm["hidden"] and dark_confirm["title"] == "最终确认更新写入"
                and dark_confirm["applyText"] == "确认写入（2 项）" and not dark_confirm["applyDisabled"]
                and inside(dark_confirm["panel"], dvp) and inside(dark_confirm["view"], dark_confirm["panel"])
                and inside(dark_confirm["apply"], dark_confirm["panel"]) and inside(dark_confirm["cancel"], dark_confirm["panel"])
                and dark_confirm["itemBg"] != "rgba(0, 0, 0, 0)" and dark_confirm["itemColor"] != dark_confirm["itemBg"]
                and dark_confirm["diffBg"] != "rgba(0, 0, 0, 0)"
                and all(v <= 1 for v in dark_confirm["overflow"].values()),
                dark_confirm,
            )
            page.evaluate("() => document.querySelector('[data-act=theme]').click()")
            page.wait_for_timeout(260)
            check("theme toggle returns to light for the remaining scenarios", page.evaluate("() => document.documentElement.dataset.theme") == "light")
            page.locator("#cpConfirmCancel").click()
            page.wait_for_timeout(130)
            check(
                "dark-mode update confirm cancel leaves document untouched and returns to read-only chat",
                data(page) == orig_dark and view_state(page)["chat"] and view_state(page)["hint"] == "只读上下文 · 不修改导图",
                (data(page) == orig_dark, view_state(page)),
            )

            # Mobile 390x844 touch layout.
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
                    const panel = q('#copilotPanel'), add = q('#cpProposalBtn'), upd = q('#cpUpdateProposalBtn'), foot = q('.cp-compose-foot');
                    return {panel: r(panel), add: r(add), upd: r(upd), foot: r(foot), hint: r(q('#cpFootHint')), btnPressed: add.getAttribute('aria-pressed'), updPressed: upd.getAttribute('aria-pressed'),
                        vw: innerWidth, vh: innerHeight, docOverflow: document.documentElement.scrollWidth - innerWidth,
                        footOverflow: foot.scrollWidth - foot.clientWidth, panelOverflow: panel.scrollWidth - panel.clientWidth};
                }"""
            )
            check(
                "mobile: panel, both proposal toggles and footer fit in the 390x844 viewport in read-only chat view",
                mst["chat"] and mst["hint"] == "只读上下文 · 不修改导图" and mst["settings"] is False
                and m_chat_geo["btnPressed"] == "false" and m_chat_geo["updPressed"] == "false"
                and inside(m_chat_geo["panel"], mvp) and inside(m_chat_geo["add"], mvp) and inside(m_chat_geo["upd"], mvp)
                and inside(m_chat_geo["foot"], mvp)
                and m_chat_geo["add"]["right"] <= m_chat_geo["panel"]["right"] + 1 and m_chat_geo["upd"]["right"] <= m_chat_geo["panel"]["right"] + 1
                and m_chat_geo["hint"]["right"] <= m_chat_geo["add"]["left"] + 1
                and m_chat_geo["docOverflow"] <= 1 and m_chat_geo["footOverflow"] <= 1 and m_chat_geo["panelOverflow"] <= 1,
                m_chat_geo,
            )
            mpage.locator("#cpUpdateProposalBtn").tap()
            mpage.wait_for_timeout(140)
            mst = view_state(mpage)
            check(
                "mobile: tapping the update toggle enters update mode",
                mst["updPressed"] == "true" and mst["updText"] == "退出更新模式" and mst["hint"] == "更新提案模式 · 确认后才写入",
                mst,
            )
            queue("PROP:mobileupdate", {
                "kind": "sse",
                "chunk": 64,
                "delay": 0.001,
                "content": proposal_text([
                    update_item("a", ["title", "note"], {"title": "节点A", "note": "A 的备注"}, {"title": "移动端更新A", "note": "移动端新正文"}, "移动端理由一"),
                    update_item("b", ["tags"], {"tags": []}, {"tags": ["mobile", "M3.2"]}, "移动端理由二"),
                ]),
            })
            mpage.locator("#cpInput").fill("PROP:mobileupdate 移动端更新建议")
            mpage.locator("#cpSend").tap()
            poll(lambda: (view_state(mpage)["proposal"], mpage.locator("#cpStop").is_hidden()), lambda st: st[0] and st[1], "mobile update review view", timeout=12.0)
            mpage.wait_for_timeout(140)
            mps = props_state(mpage)
            m_geo = mpage.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const panel = q('#copilotPanel'), view = q('#cpProposalView'), body = q('#cpProposalView .cp-write-body'), foot = q('#cpProposalView .cp-write-foot');
                    const cardEls = [...document.querySelectorAll('#cpProposalList .cp-prop-card')];
                    const currents = [...document.querySelectorAll('#cpProposalList .cp-prop-current')];
                    const diffs = [...document.querySelectorAll('#cpProposalList .cp-prop-diff')];
                    return {
                        panel: r(panel), view: r(view), body: r(body), foot: r(foot),
                        cards: cardEls.map(r), cardOverflow: cardEls.map(c => c.scrollWidth - c.clientWidth),
                        currents: currents.map(r), currentOverflow: currents.map(c => c.scrollWidth - c.clientWidth),
                        diffs: diffs.map(r), diffOverflow: diffs.map(c => c.scrollWidth - c.clientWidth),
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
                "mobile: update review cards with snapshot/diff blocks, inputs and buttons stay within panel width with no overflow",
                len(mps["cards"]) == 2 and mps["cards"][0]["fields"] == ["title", "note"] and mps["cards"][1]["fields"] == ["tags"]
                and m_geo["orbState"] == "idle" and all(c["left"] >= m_geo["body"]["left"] - 1 and c["right"] <= m_geo["body"]["right"] + 1 for c in m_geo["cards"])
                and all(c["left"] >= m_geo["body"]["left"] - 1 and c["right"] <= m_geo["body"]["right"] + 1 for c in m_geo["currents"] + m_geo["diffs"])
                and all(i["left"] >= m_geo["body"]["left"] - 1 and i["right"] <= m_geo["body"]["right"] + 1 for i in m_geo["inputs"])
                and all(b["left"] >= m_geo["body"]["left"] - 1 and b["right"] <= m_geo["body"]["right"] + 1 for b in m_geo["btns"])
                and inside(m_geo["panel"], mvp) and inside(m_geo["view"], m_geo["panel"]) and inside(m_geo["foot"], m_geo["panel"])
                and inside(m_geo["next"], m_geo["panel"]) and inside(m_geo["cancel"], m_geo["panel"]) and inside(m_geo["orb"], mvp)
                and m_geo["docOverflow"] <= 1 and all(v <= 1 for v in m_geo["overflow"].values())
                and all(v <= 1 for v in m_geo["cardOverflow"] + m_geo["currentOverflow"] + m_geo["diffOverflow"]),
                (m_geo, mps["meta"]),
            )
            mpage.locator('#cpProposalList .cp-prop-card[data-prop-idx="0"] [data-prop-act="accept"]').tap()
            mpage.wait_for_timeout(90)
            mpage.locator('#cpProposalList .cp-prop-card[data-prop-idx="1"] [data-prop-act="accept"]').tap()
            mpage.wait_for_timeout(90)
            mps = props_state(mpage)
            check(
                "mobile: tapping accept updates both update cards and enables next",
                all(c["status"] == "已接受" for c in mps["cards"]) and not mps["nextDisabled"] and mps["nextText"] == "下一步：最终确认（2 项）",
                (mps["cards"], mps["nextText"]),
            )
            mpage.locator("#cpProposalNext").tap()
            mpage.wait_for_timeout(150)
            m_cs = confirm_state(mpage)
            m_cgeo = mpage.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const panel = q('#copilotPanel'), view = q('#cpConfirmView'), body = q('#cpConfirmView .cp-write-body');
                    const items = [...document.querySelectorAll('#cpConfirmList .cp-confirm-item')];
                    const diffs = [...document.querySelectorAll('#cpConfirmList .cp-prop-diff')];
                    return {panel: r(panel), view: r(view), body: r(body), items: items.map(r), diffs: diffs.map(r),
                        apply: r(q('#cpConfirmApply')), cancel: r(q('#cpConfirmCancel')),
                        overflow: {panel: panel.scrollWidth - panel.clientWidth, view: view.scrollWidth - view.clientWidth, body: body.scrollWidth - body.clientWidth},
                        itemOverflow: items.map(x => x.scrollWidth - x.clientWidth), diffOverflow: diffs.map(x => x.scrollWidth - x.clientWidth),
                        docOverflow: document.documentElement.scrollWidth - innerWidth};
                }"""
            )
            check(
                "mobile: update confirm view with 2 items and diffs fits panel/viewport; apply/cancel reachable",
                m_cs["title"] == "最终确认更新写入" and len(m_cs["items"]) == 2 and m_cs["applyText"] == "确认写入（2 项）"
                and not m_cs["applyDisabled"] and inside(m_cgeo["panel"], mvp) and inside(m_cgeo["view"], m_cgeo["panel"])
                and inside(m_cgeo["apply"], m_cgeo["panel"]) and inside(m_cgeo["cancel"], m_cgeo["panel"])
                and all(it["left"] >= m_cgeo["body"]["left"] - 1 and it["right"] <= m_cgeo["body"]["right"] + 1 for it in m_cgeo["items"])
                and all(it["left"] >= m_cgeo["body"]["left"] - 1 and it["right"] <= m_cgeo["body"]["right"] + 1 for it in m_cgeo["diffs"])
                and m_cgeo["docOverflow"] <= 1 and all(v <= 1 for v in m_cgeo["overflow"].values())
                and all(v <= 1 for v in m_cgeo["itemOverflow"] + m_cgeo["diffOverflow"]),
                (m_cs, m_cgeo),
            )
            mpage.locator("#cpConfirmApply").tap()
            mpage.wait_for_timeout(400)
            mafter = data(mpage)
            mst = view_state(mpage)
            m_after = mpage.evaluate(
                """() => {
                    const q = s => document.querySelector(s);
                    const r = el => { const b = el.getBoundingClientRect(); return {left:b.left, top:b.top, right:b.right, bottom:b.bottom, width:b.width, height:b.height}; };
                    const panel = q('#copilotPanel');
                    return {panel: r(panel), docOverflow: document.documentElement.scrollWidth - innerWidth, panelOverflow: panel.scrollWidth - panel.clientWidth, orbState: q('#copilotOrb').dataset.state,
                        notices: document.querySelectorAll('#cpMessages .cp-notice').length};
                }"""
            )
            check(
                "mobile: tapping apply writes both update items, shows notice/toast and returns to read-only chat",
                find_node(mafter, "a")["text"] == "移动端更新A" and find_node(mafter, "a").get("note") == "移动端新正文"
                and find_node(mafter, "b").get("tags") == ["mobile", "M3.2"] and find_node(mafter, "a").get("tags") == ["t1"]
                and mst["chat"] and not mst["proposal"] and not mst["confirm"]
                and mst["updPressed"] == "false" and mst["hint"] == "只读上下文 · 不修改导图"
                and mst["toast"] == "已写入 2 项节点更新变更" and m_after["notices"] == 1
                and m_after["orbState"] == "idle",
                (mst, m_after, find_node(mafter, "a"), find_node(mafter, "b")),
            )
            check(
                "mobile: after writing, panel/orb remain inside viewport with no page overflow",
                inside(m_after["panel"], mvp) and m_after["docOverflow"] <= 1 and m_after["panelOverflow"] <= 1,
                m_after,
            )
            secret_m = mpage.evaluate("(secret) => [JSON.stringify(MindCanvas.getData()).includes(secret), document.body.innerText.includes(secret), JSON.stringify(localStorage).includes(secret)]", SECRET)
            check("mobile: API key never leaks into document/localStorage/DOM", secret_m == [False, False, False], secret_m)
            mctx.close()

            # ------------------------------------------------------------------
            # Results (extended sections below)
            # ------------------------------------------------------------------
            for e in page_errors:
                check(f"no uncaught page error: {e}", False)
            check("no uncaught page errors across update scenarios", not page_errors, page_errors)
            key_console = [t for t in console_logs if SECRET in t[2]]
            check("API key never appears in console output", not key_console, key_console)
            unexpected = [t for t in console_logs if t[1] == "error" and "Failed to load resource" not in t[2]]
            check("no unexpected console errors besides expected mock failures", not unexpected, unexpected)
            browser.close()
            browser = None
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

    passed = sum(1 for _, ok, _ in checks if ok)
    failed = len(checks) - passed
    print("\n" + ("=" * 70))
    print(f"COPILOT UPDATE RESULT: {passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
