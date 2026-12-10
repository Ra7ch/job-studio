"""Compact Playwright DOM observer & safe browser action executor for 3B-8B local models."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from playwright.sync_api import Page

SUBMIT_RE = re.compile(
    r"\b(submit|submit application|send application|send message|complete application|"
    r"confirm and send|confirm & send|finish application|send)\b",
    re.I,
)

CAPTCHA_RE = re.compile(
    r"(verify you are human|i'm not a robot|cloudflare|turnstile|hcaptcha|recaptcha|"
    r"security verification|quick security check|attention required!|sorry, you have been blocked)",
    re.I,
)

EXTRACT_JS = r"""
() => {
  document.querySelectorAll('[data-agent-id]').forEach(el => el.removeAttribute('data-agent-id'));

  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    if (rect.bottom < -40 || rect.top > window.innerHeight + 600) return false;
    return true;
  };

  const candidates = Array.from(document.querySelectorAll(
    'a[href], button, input, textarea, select, [role="button"], [role="combobox"], [role="option"], [contenteditable="true"]'
  ));

  const scored = [];
  for (const el of candidates) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const id = el.id || '';
    const name = el.getAttribute('name') || '';

    if (type === 'hidden') continue;
    if (id === 'hp' || name === '_gotcha' || name === 'bot-field') continue;
    if (type !== 'file' && !isVisible(el)) continue;

    // Semantic DOM pruning: skip footer/nav social clutter so small local LLMs focus on high-signal actions
    const href = tag === 'a' ? (el.href || '') : '';
    const inFooter = Boolean(el.closest('footer'));
    if (inFooter && !/career|job|apply|contact|join|hiring/i.test(href + ' ' + (el.innerText || ''))) continue;
    if (/facebook\.com|instagram\.com|twitter\.com|x\.com\/|youtube\.com|tiktok\.com|privacy|cookie|terms/i.test(href)) continue;

    let label = '';
    if (id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(id)}"]`);
      if (lbl) label = lbl.innerText.trim();
    }
    if (!label && el.closest('label')) label = el.closest('label').innerText.trim();
    const aria = el.getAttribute('aria-label') || '';
    const ph = el.getAttribute('placeholder') || '';
    const text = (el.innerText || el.value || '').trim();

    const desc = (label || aria || ph || text || name || id || '').replace(/\s+/g, ' ').slice(0, 70);
    if (!desc && type !== 'file') continue;

    // Priority ranking: form inputs > apply/career buttons > job links > generic links
    let prio = 1;
    if (tag === 'input' || tag === 'textarea' || tag === 'select') prio = 5;
    else if (/apply|application|job|career|engineer|developer|software|hiring|next|submit|continue|search/i.test(desc + ' ' + href)) prio = 4;
    else if (tag === 'button') prio = 3;

    scored.push({
      el,
      prio,
      tag,
      type: type || el.getAttribute('role') || '',
      desc,
      val: (tag === 'input' || tag === 'textarea' || tag === 'select') && type !== 'file' ? String(el.value || '').slice(0, 40) : '',
      href: href.slice(0, 90),
    });
  }

  // Keep DOM document order among top 30 highest-priority elements
  const top = scored.slice(0, 48).sort((a, b) => b.prio - a.prio).slice(0, 30);
  const topSet = new Set(top.map(x => x.el));
  const items = [];
  let idx = 1;
  for (const s of scored) {
    if (!topSet.has(s.el)) continue;
    s.el.setAttribute('data-agent-id', String(idx));
    items.push({
      id: idx,
      tag: s.tag,
      type: s.type,
      desc: s.desc,
      val: s.val,
      href: s.href,
    });
    idx++;
  }

  const mainEl = document.querySelector('main, article, [role="main"]') || document.body;
  const bodyText = (mainEl ? mainEl.innerText : '')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
    .slice(0, 950);

  return {url: location.href, title: document.title, elements: items, bodyText};
}
"""


def dismiss_cookie_banners(page: Page) -> None:
    """Best-effort dismissal of GDPR/cookie banners so local models don't waste steps on overlays."""
    try:
        page.evaluate(
            """() => {
                const sels = [
                    '#onetrust-accept-btn-handler',
                    '#onetrust-reject-all-handler',
                    'button[id*="cookie" i]',
                    'button[class*="cookie" i]',
                    '[aria-label*="close" i]',
                    '[aria-label*="dismiss" i]',
                ];
                for (const s of sels) {
                    const btn = document.querySelector(s);
                    if (btn && btn.offsetParent !== null) { btn.click(); return; }
                }
                const btns = Array.from(document.querySelectorAll('button'));
                for (const b of btns) {
                    const t = (b.innerText || '').trim().toLowerCase();
                    if (/^(accept all|accept cookies|reject all|i agree|got it|allow all)$/.test(t) && b.offsetParent !== null) {
                        b.click();
                        return;
                    }
                }
            }"""
        )
    except Exception:
        pass


def observe_page(page: Page) -> tuple[str, dict]:
    dismiss_cookie_banners(page)
    data = page.evaluate(EXTRACT_JS)
    lines = [
        f"URL: {data['url']}",
        f"TITLE: {data['title']}",
        "ELEMENTS:",
    ]
    for el in data["elements"]:
        extra = f" [val={el['val']!r}]" if el["val"] else ""
        if el["href"] and el["tag"] == "a":
            extra += f" -> {el['href']}"
        lines.append(f"[{el['id']}] <{el['tag']}:{el['type']}> {el['desc']}{extra}")
    lines.append("TEXT:")
    lines.append(data["bodyText"])
    return "\n".join(lines), data


def has_captcha_gate(page_data: dict) -> bool:
    text = (page_data.get("title", "") + "\n" + page_data.get("bodyText", ""))[:1200]
    return bool(CAPTCHA_RE.search(text))


def _parse_eid(args: dict) -> int:
    for key in ("id", "element_id", "element", "index", "target"):
        if key in args and args[key] is not None:
            m = re.search(r"\d+", str(args[key]))
            if m:
                return int(m.group(0))
    return -1


def execute_basic_browser_action(
    page: Page,
    action: str,
    args: dict,
    page_data: dict,
    auto_submit: bool,
    pause_cb: Callable[[str, str], bool],
) -> tuple[str, bool]:
    """Execute goto, click, type, scroll, back, pause_for_human."""
    if action == "goto":
        url = str(args.get("url", "")).strip()
        if not url:
            return "ERROR: missing url argument.", False
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1200)
        return f"Navigated to {page.url}", False

    if action == "click":
        eid = _parse_eid(args)
        el_meta = next((e for e in page_data.get("elements", []) if e["id"] == eid), None)
        if not el_meta:
            return f"ERROR: Element [{eid}] not found on current page.", False
        desc = el_meta.get("desc", "")
        if not auto_submit and SUBMIT_RE.search(desc):
            loc = page.locator(f'[data-agent-id="{eid}"]').first
            try:
                loc.scroll_into_view_if_needed()
            except Exception:
                pass
            should_stop = pause_cb(
                "HALT_BEFORE_SUBMIT",
                f"Agent wants to click [{eid}] {desc!r} on {page.url}. Review Chrome, click Submit if ready, then Resume/Stop.",
            )
            return ("User stopped at submit gate.", True) if should_stop else (f"Halted before {desc!r}; resumed.", False)
        loc = page.locator(f'[data-agent-id="{eid}"]').first
        loc.scroll_into_view_if_needed()
        loc.click(timeout=10000)
        page.wait_for_timeout(1200)
        return f"Clicked [{eid}] {desc!r}. URL={page.url}", False

    if action == "type":
        eid = _parse_eid(args)
        text = str(args.get("text", args.get("value", "")))
        press_enter = bool(args.get("press_enter", False))
        loc = page.locator(f'[data-agent-id="{eid}"]').first
        if loc.count() == 0:
            return f"ERROR: Input element [{eid}] not found.", False
        loc.scroll_into_view_if_needed()
        loc.click(timeout=8000)
        loc.fill(text, timeout=10000)
        if press_enter:
            loc.press("Enter")
            page.wait_for_timeout(1500)
        return f"Typed {text[:40]!r} into [{eid}].", False

    if action == "scroll":
        direction = str(args.get("direction", "down")).lower()
        page.mouse.wheel(0, 700 if direction == "down" else -700)
        page.wait_for_timeout(700)
        return f"Scrolled {direction}.", False

    if action == "back":
        page.go_back(wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(1000)
        return f"Went back to {page.url}", False

    if action == "pause_for_human":
        reason = str(args.get("reason", "Human action required (login / CAPTCHA / review)."))
        should_stop = pause_cb("HUMAN_ACTION_NEEDED", f"{reason} (URL: {page.url})")
        return ("User ended session.", True) if should_stop else ("Human resumed.", False)

    return f"ERROR: Unknown action {action!r}", False
