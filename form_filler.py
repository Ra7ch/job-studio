"""Universal Edge-Case-Proof Form Inspector & Deterministic + QA-Bank + LLM Filler.

Handles real-world ATS & custom career forms cleanly:
1. Recursive Open Shadow DOM + Multi-Iframe inspection (Greenhouse, Ashby, Lever, Recruitee, Workday).
2. Multi-form scoping (picks Careers/Application form; ignores Request-a-Demo & Newsletter forms).
3. Strict honeypot protection (off-screen -9999px, aria-hidden, bot-field, hp, _gotcha, "Leave this empty").
4. Deterministic + QA Memory Bank (`qa_bank.py`) pre-fill: name, email, phone, URLs, country,
   years-of-experience bucket matching, timezone, sponsorship, notice period, consent, CV + Transcript uploads.
5. React-Select / custom `<div>` listbox handler + React/Formik input/change/blur event sync + value verification.
6. Conditional-field Pass-2 re-scan loop (catches fields revealed after clicking Yes/No or Country).
7. Multi-step wizard support (`Next` / `Continue` / `Save & Continue` advancement while ALWAYS halting before final `Submit`).
8. Full ATS CV Tailoring (`ats_tailor.py`) + Always-On Humanizer (`humanizer.py`) on every essay answer.
9. Non-blocking `keep_tab` mode leaves filled form tabs open in Chrome for human review & Submit.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import Frame, Page

from ats_tailor import tailor_cover_letter_for_job, tailor_cv_for_job
from doc_generator import generate_cover_letter
from humanizer import humanize_text
from llm_client import LLM, chat_json, model_supports_thinking
from profile_store import format_profile_for_prompt, load_manifest, load_profile
from qa_bank import load_qa_bank, log_pending_qa, match_qa_answer, rank_projects_for_question

HONEYPOT_RE = re.compile(r"^(hp|_gotcha|bot-field|website_url|honeypot)$", re.I)

INSPECT_FORM_JS = r"""
() => {
  // Deep recursive query helper that traverses both light DOM and open Shadow DOM trees
  const queryAllDeep = (rootNode, selector) => {
    const out = [];
    const seen = new Set();
    const visit = (node) => {
      if (!node || !node.querySelectorAll) return;
      try {
        node.querySelectorAll(selector).forEach(el => {
          if (!seen.has(el)) { seen.add(el); out.push(el); }
        });
      } catch (e) {}
      try {
        node.querySelectorAll('*').forEach(el => {
          if (el.shadowRoot) visit(el.shadowRoot);
        });
      } catch (e) {}
    };
    visit(rootNode);
    return out;
  };

  queryAllDeep(document, '[data-ff-id]').forEach(el => el.removeAttribute('data-ff-id'));

  const isVisible = (el) => {
    if (!el) return false;
    const s = window.getComputedStyle(el);
    if (!s || s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    // Catch offscreen -9999px honeypots too
    if (r.width < 2 || r.height < 2 || r.right < 0 || r.left < -100) return false;
    return true;
  };

  const getLocalRoot = (el) => (el && el.getRootNode ? el.getRootNode() : document);

  const findLabelFor = (el) => {
    const id = el.id || '';
    if (!id) return null;
    const lr = getLocalRoot(el);
    try {
      const l = lr.querySelector(`label[for="${CSS.escape(id)}"]`);
      if (l) return l;
    } catch (e) {}
    try {
      return document.querySelector(`label[for="${CSS.escape(id)}"]`);
    } catch (e) {
      return null;
    }
  };

  // Tailwind sr-only / opacity-0 custom radios & checkboxes wrap an invisible <input> inside a visible <label>
  const isControlAccessible = (el, type) => {
    if (type === 'file') return true;
    if (isVisible(el)) return true;
    if (type === 'radio' || type === 'checkbox') {
      const s = window.getComputedStyle(el);
      if (s && s.display === 'none') return false;
      const lbl = findLabelFor(el) || el.closest('label');
      if (lbl && isVisible(lbl)) return true;
    }
    return false;
  };

  const isHoneypot = (el) => {
    const id = (el.id || '').toLowerCase();
    const name = (el.getAttribute('name') || '').toLowerCase();
    if (id === 'hp' || name === '_gotcha' || name === 'bot-field' || name === 'honeypot') return true;
    if (el.getAttribute('aria-hidden') === 'true' && el.getAttribute('tabindex') === '-1') return true;
    const lbl = el.closest('label') || findLabelFor(el);
    const parent = el.parentElement;
    const narrowWrap = (lbl ? lbl.innerText : '') + ' ' + (parent && parent.querySelectorAll('input, textarea, select').length <= 1 ? (parent.innerText || '') : '');
    const wrap = narrowWrap.toLowerCase();
    if (wrap.includes('leave this empty') || wrap.includes("don't fill") || wrap.includes('do not fill')) return true;
    return false;
  };

  const isCaptchaInput = (el, type) => {
    if (!['text', ''].includes(type)) return false;
    const box = el.closest('div, section, fieldset');
    const outer = box && box.parentElement ? box.parentElement : box;
    for (const scope of [box, outer]) {
      if (!scope || scope.querySelectorAll('input, textarea, select').length > 3) continue;
      if (scope.querySelector('img[src*="captcha" i], img[alt*="captcha" i], img[src^="data:image"], [aria-label*="captcha" i], [title*="captcha" i], [class*="captcha" i]')) {
        return true;
      }
      const hasImg = !!scope.querySelector('img');
      const hasReload = !!scope.querySelector('button svg, a svg, [class*="refresh" i], [class*="reload" i]');
      if (hasImg && hasReload && (scope.innerText || '').length < 180) return true;
    }
    const hint = ((el.getAttribute('placeholder') || '') + ' ' + (el.getAttribute('name') || '') + ' ' + (el.id || '')).toLowerCase();
    return /\bcaptcha\b|security[\s_-]?code|human[\s_-]?verif/.test(hint);
  };

  let hasImageCaptcha = false;

  // Pick the best <form> if page has multiple (e.g. "Request a demo" vs "Apply or express interest")
  const activeDlg = document.querySelector('dialog[open], dialog[data-testid="dialog"], [data-testid="dialog"], [role="dialog"]');
  if (location.hostname.includes('linkedin.com') && location.pathname.startsWith('/jobs')) {
    if (!activeDlg || activeDlg.querySelectorAll('input, textarea, select').length === 0) {
      return { url: location.href, title: document.title, fields: [], buttons: [], headerText: '' };
    }
  }
  const forms = Array.from(document.querySelectorAll('form'));
  let root = (activeDlg && activeDlg.querySelectorAll('input, textarea, select').length > 0) ? activeDlg : document;
  let pickedFormInfo = '';
  if (root === document && forms.length > 1) {
    let bestForm = null;
    let bestScore = -9999;
    for (const f of forms) {
      const txt = (f.innerText || '').toLowerCase();
      const clsId = ((f.id || '') + ' ' + (f.className || '') + ' ' + (f.getAttribute('name') || '')).toLowerCase();
      const btnTxt = Array.from(f.querySelectorAll('button, input[type="submit"]')).map(b => (b.innerText || b.value || '').toLowerCase()).join(' ');
      let sc = 0;
      if (queryAllDeep(f, 'input[type="file"]').length > 0) sc += 60;
      if (f.closest('dialog, [role="dialog"], [data-testid="dialog"]')) sc += 100;
      if (/apply|application|candidate|career|resume|cv|express interest|role/.test(txt + ' ' + clsId + ' ' + btnTxt)) sc += 40;
      if (f.closest('#apply, #careers, [id*="apply"], [id*="career"]')) sc += 30;
      if (/request a demo|request my demo|book a demo|schedule.*demo|newsletter|subscribe|sign in|log in|contact sales/.test(txt + ' ' + btnTxt)) sc -= 120;
      if (sc > bestScore) { bestScore = sc; bestForm = f; }
    }
    if (bestForm && bestScore > -50) {
      root = bestForm;
      pickedFormInfo = (bestForm.innerText || '').replace(/\s+/g, ' ').slice(0, 140);
    }
  } else if (root === document && forms.length === 1) {
    const f = forms[0];
    const txt = (f.innerText || '').toLowerCase();
    if (!/newsletter|subscribe to updates/.test(txt)) {
      root = f;
    }
  }

  const getQuestionLabel = (el, fallback, isGroupedChoice = false) => {
    if (!isGroupedChoice) {
      const l = findLabelFor(el);
      if (l && l.innerText.trim()) return l.innerText.trim();
    }
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const lr = getLocalRoot(el);
      const t = labelledBy.split(/\s+/).map(id => (lr.getElementById ? lr.getElementById(id) : document.getElementById(id))?.innerText || '').join(' ').trim();
      if (t) return t;
    }
    if (isGroupedChoice) {
      const grpBox = el.closest('.ashby-application-form-field-entry, fieldset, [class*="field-entry"], [class*="form-group"], .field-wrap');
      if (grpBox) {
        const optionNodes = new Set(Array.from(grpBox.querySelectorAll('input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"]')).map(x => x.closest('label') || x).filter(Boolean));
        for (const q of grpBox.querySelectorAll('legend, h2, h3, h4, p, label, span[class*="label"], div[class*="label"]')) {
          if (optionNodes.has(q) || q.matches('[role="radio"], [role="checkbox"]') || q.querySelector('input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"]')) continue;
          const qt = (q.innerText || '').replace(/\s+/g, ' ').trim();
          if (qt.length > 3 && qt.length < 220 && !/^(?:\d[\d,]*\s*\/\s*\d|this field is required)/i.test(qt)) {
            return qt;
          }
        }
      }
    }
    let cur = (isGroupedChoice && el.closest('label')) ? el.closest('label').parentElement : el.parentElement;
    for (let d = 0; d < 5 && cur && cur !== root && cur.tagName !== 'FORM'; d++) {
      for (const q of cur.querySelectorAll(':scope > label, :scope > legend, :scope > p, :scope > span, :scope > h2, :scope > h3, :scope > h4, :scope > div')) {
        if (q.matches('[role="radio"], [role="checkbox"]') || q.querySelector('input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"]')) continue;
        if (q === el || q.contains(el)) continue;
        const t = (q.innerText || '').replace(/\s+/g, ' ').trim();
        if (
          /^(?:\d[\d,]*\s*\/\s*\d|this field is required|ce champ est obligatoire|please enter a valid)/i.test(t)
          || /\bof\s+[\d,]+\s+characters?\b/i.test(t)
        ) continue;
        if (t.length > 2 && t.length < 180) return t;
      }
      cur = cur.parentElement;
    }
    if (!isGroupedChoice && el.closest('label')) return el.closest('label').innerText.trim();
    const aria = el.getAttribute('aria-label') || '';
    const ph = el.getAttribute('placeholder') || '';
    return (aria || ph || fallback || '').trim();
  };

  const fields = [];
  let idx = 1;
  const controls = queryAllDeep(
    root,
    'input, textarea, select, [role="combobox"], [role="checkbox"], [role="radio"], [aria-haspopup="listbox"], [class*="select__control"], [contenteditable="true"]'
  );
  const seenRadioNames = new Set();
  const seenRoleRadioGroups = new Set();
  const seenMultiCheckNames = new Set();

  for (const el of controls) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    const role = (el.getAttribute('role') || '').toLowerCase();
    const hasPopup = (el.getAttribute('aria-haspopup') || '').toLowerCase();
    const cls = String(el.className || '').toLowerCase();
    const id = el.id || '';
    const name = el.getAttribute('name') || '';

    if (type === 'hidden' || type === 'submit' || type === 'image' || (type === 'button' && role !== 'checkbox' && role !== 'radio')) continue;
    if (el.readOnly || el.disabled) continue;
    if (isHoneypot(el)) continue;
    if (isCaptchaInput(el, type)) { hasImageCaptcha = true; continue; }
    if (role !== 'radio' && !isControlAccessible(el, type)) continue;
    // Skip internal react-select search input if its parent select__control was already captured
    if (tag === 'input' && el.closest('[data-ff-id][class*="select__control"]')) continue;

    // Group ARIA role="radio" groups (e.g. Radix / modern Tailwind radio buttons without native <input>)
    if (role === 'radio' && tag !== 'input') {
      const grp = el.closest('[role="radiogroup"], fieldset, [class*="field-entry"], [class*="form-group"]') || el.parentElement;
      if (!grp || seenRoleRadioGroups.has(grp)) continue;
      seenRoleRadioGroups.add(grp);
      const rItems = queryAllDeep(grp, '[role="radio"]').filter(isVisible);
      const opts = rItems.map(r => (r.innerText || r.getAttribute('aria-label') || r.getAttribute('value') || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
      const anyChecked = rItems.some(r => r.getAttribute('aria-checked') === 'true' || r.getAttribute('data-state') === 'checked');
      const qLabel = getQuestionLabel(grp, name || id, true);
      if (opts.length >= 2) {
        grp.setAttribute('data-ff-id', String(idx));
        fields.push({
          idx, kind: 'radio', name: name || id, id, label: qLabel.replace(/\s+/g, ' ').slice(0, 140),
          options: opts.slice(0, 12), required: grp.getAttribute('aria-required') === 'true' || qLabel.includes('*'),
          value: anyChecked ? 'CHECKED' : '', checked: anyChecked, inShadow: getLocalRoot(el) !== document,
        });
        idx++;
      }
      continue;
    }

    // Group radio buttons cleanly
    if (type === 'radio' && name) {
      if (seenRadioNames.has(name)) continue;
      seenRadioNames.add(name);
      const lr = getLocalRoot(el);
      const scope = (lr === document ? root : lr);
      const group = queryAllDeep(scope, `input[type="radio"][name="${CSS.escape(name)}"]`);
      const opts = group.map(r => {
        const lbl = findLabelFor(r);
        return ((lbl ? lbl.innerText : '') || (r.closest('label') ? r.closest('label').innerText : '') || r.value || '').replace(/\s+/g, ' ').trim();
      }).filter(Boolean);
      const anyChecked = group.some(r => !!r.checked);
      const qLabel = getQuestionLabel(el, name, true);
      el.setAttribute('data-ff-id', String(idx));
      fields.push({
        idx, kind: 'radio', name, id, label: qLabel.replace(/\s+/g, ' ').slice(0, 140),
        options: opts.slice(0, 12), required: !!el.required || el.getAttribute('aria-required') === 'true' || qLabel.includes('*'), value: anyChecked ? 'CHECKED' : '', checked: anyChecked,
        inShadow: getLocalRoot(el) !== document,
      });
      idx++;
      continue;
    }

    // Group multi-option checkboxes sharing the same name
    if (type === 'checkbox' && name) {
      const lr = getLocalRoot(el);
      const scope = (lr === document ? root : lr);
      const sameName = queryAllDeep(scope, `input[type="checkbox"][name="${CSS.escape(name)}"]`);
      if (sameName.length > 1) {
        if (seenMultiCheckNames.has(name)) continue;
        seenMultiCheckNames.add(name);
        const opts = sameName.map(c => {
          const lbl = findLabelFor(c);
          return ((lbl ? lbl.innerText : '') || (c.closest('label') ? c.closest('label').innerText : '') || c.value || '').replace(/\s+/g, ' ').trim();
        }).filter(Boolean);
        const anyChecked = sameName.some(c => !!c.checked);
        const qLabel = getQuestionLabel(el, name, true);
        el.setAttribute('data-ff-id', String(idx));
        fields.push({
          idx, kind: 'checkbox_group', name, id, label: qLabel.replace(/\s+/g, ' ').slice(0, 140),
          options: opts, required: false, value: anyChecked ? 'CHECKED' : '', checked: anyChecked,
          inShadow: getLocalRoot(el) !== document,
        });
        idx++;
        continue;
      }
    }

    const ph = el.getAttribute('placeholder') || '';
    const finalLabel = getQuestionLabel(el, name || id || type).replace(/\s+/g, ' ').slice(0, 140);

    let kind = tag;
    if (cls.includes('select__control') || (hasPopup === 'listbox' && tag !== 'select') || (role === 'combobox' && tag !== 'input')) {
      kind = 'custom_select';
    } else if (role === 'combobox') {
      kind = 'combobox';
    } else if (type === 'file') {
      kind = 'file';
    } else if (type === 'checkbox' || role === 'checkbox') {
      kind = 'checkbox';
    } else if (tag === 'select') {
      kind = 'select';
    } else if (tag === 'textarea') {
      kind = 'textarea';
    } else {
      kind = 'text';
    }

    let options = [];
    if (tag === 'select') {
      options = Array.from(el.options).map(o => o.text.trim()).filter(Boolean).slice(0, 50);
    }

    let currentVal = '';
    if (kind === 'custom_select') {
      const singleVal = el.querySelector('[class*="single-value"], [class*="singleValue"], [data-selected-value]');
      const rawTxt = (singleVal ? singleVal.innerText : '').trim().slice(0, 60);
      currentVal = /^(select|choose|pick)\b/i.test(rawTxt) ? '' : rawTxt;
    } else if (tag === 'select') {
      const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
      const optTxt = (opt ? opt.text : '').trim().slice(0, 60);
      currentVal = (!opt || !el.value || /^(select|choose|pick|year|month|day|--)\b/i.test(optTxt)) ? '' : optTxt;
    } else if (type !== 'file') {
      currentVal = String(el.value || '').slice(0, 60);
    }

    el.setAttribute('data-ff-id', String(idx));
    fields.push({
      idx,
      kind,
      type,
      name,
      id,
      label: finalLabel,
      placeholder: ph.slice(0, 60),
      options,
      required: !!el.required || el.getAttribute('aria-required') === 'true' || finalLabel.includes('*'),
      value: currentVal,
      checked: (type === 'checkbox' || role === 'checkbox')
        ? (role === 'checkbox' ? el.getAttribute('aria-checked') === 'true' : !!el.checked)
        : false,
      inShadow: getLocalRoot(el) !== document,
    });
    idx++;
  }

  // Ashby-style / custom Yes/No button groups
  const entries = queryAllDeep(root, '.ashby-application-form-field-entry, [role="radiogroup"], [class*="field-entry"], [class*="question"]');
  for (const box of entries) {
    if (!isVisible(box) || box.querySelector('[data-ff-id]') || box.hasAttribute('data-ff-id')) continue;
    const btns = Array.from(box.querySelectorAll('button')).filter(isVisible);
    if (btns.length >= 2 && btns.length <= 5) {
      const opts = btns.map(b => (b.innerText || '').trim()).filter(t => t && t.length <= 45);
      const lbl = (box.querySelector('label, legend, span, p')?.innerText || box.innerText.split('\n')[0] || '').trim();
      if (opts.length >= 2 && lbl && !opts.includes(lbl)) {
        box.setAttribute('data-ff-id', String(idx));
        fields.push({
          idx, kind: 'button_choice', name: '', id: '', label: lbl.slice(0, 140),
          options: opts, required: lbl.includes('*'), value: '', checked: false, inShadow: false
        });
        idx++;
      }
    }
  }

  const buttons = queryAllDeep(root, 'button, input[type="submit"]')
    .filter(isVisible)
    .map(b => (b.innerText || b.value || '').replace(/\s+/g, ' ').trim())
    .filter(t => t && t.length < 45)
    .slice(0, 20);

  const headerText = ((pickedFormInfo ? pickedFormInfo + ' | ' : '') + (document.body ? document.body.innerText : '')).replace(/\s+/g, ' ').slice(0, 2200);
  return {
    url: location.href,
    title: document.title,
    fields,
    buttons,
    headerText,
    hasImageCaptcha,
  };
}
"""

MAP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "company": {"type": "string"},
        "role_title": {"type": "string"},
        "should_tailor_cv": {"type": "boolean"},
        "cover_letter_text": {"type": "string"},
        "fills": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "idx": {"type": "integer"},
                    "thought": {"type": "string"},
                    "skip": {"type": "boolean"},
                    "value": {"type": "string"},
                    "file_role": {"type": "string"},
                },
                "required": ["idx"],
            },
        },
    },
    "required": ["fills"],
}


def inspect_form(target: Page | Frame) -> dict[str, Any]:
    return target.evaluate(INSPECT_FORM_JS)


def _find_submit_button(target: Page | Frame):
    for pat in (
        re.compile(r"submit\s+application", re.I),
        re.compile(r"send\s+application", re.I),
        re.compile(r"complete\s+application", re.I),
        re.compile(r"envoyer(\s+(ma|votre)\s+candidature)?", re.I),
        re.compile(r"^postuler(\s+maintenant)?$", re.I),
        re.compile(r"^submit$", re.I),
        re.compile(r"^apply\s+now$", re.I),
        re.compile(r"^apply$", re.I),
        re.compile(r"^send$", re.I),
    ):
        loc = target.get_by_role("button", name=pat)
        if loc.count() > 0 and loc.first.is_visible():
            return loc.first
    return None


def _find_next_step_button(target: Page | Frame):
    for pat in (
        re.compile(r"^save\s*(&|and)\s*continue$", re.I),
        re.compile(r"^next(\s+step)?$", re.I),
        re.compile(r"^review(\s+application)?$", re.I),
        re.compile(r"^continue$", re.I),
        re.compile(r"^start$", re.I),
        re.compile(r"^ok\b", re.I),
    ):
        loc = target.get_by_role("button", name=pat)
        if loc.count() > 0 and loc.first.is_visible():
            return loc.first
    return None


def _pick_country_select_option(options: list[str], profile: dict[str, Any]) -> tuple[str | None, bool]:
    loc_str = (profile.get("location") or "").lower()
    country = loc_str.split(",")[-1].strip() if loc_str else ""
    clean_opts = [o for o in options if o and not re.match(r"^(pick|select|choose)\b", o, re.I)]
    if not clean_opts:
        return None, False

    if country:
        for opt in clean_opts:
            if country in opt.lower() or opt.lower() in country:
                return opt, False

    for fallback_pat in (r"somewhere else", r"^other", r"outside", r"international", r"worldwide", r"global", r"rest of"):
        for opt in clean_opts:
            if re.search(fallback_pat, opt, re.I):
                return opt, False

    return None, True


def _deterministic_value_for_field(
    f: dict[str, Any],
    profile: dict[str, Any],
    file_registry: dict[str, str],
    qa_bank: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
    """Return (text_or_choice_val, file_role, warning_if_incompatible) without an LLM call."""
    kind = f["kind"]
    sig = f"{f.get('name','')} {f.get('id','')} {f.get('label','')} {f.get('placeholder','')}".lower()
    full_name = (profile.get("full_name") or "").strip()
    parts = full_name.split()
    first_name = parts[0] if parts else ""
    last_name = " ".join(parts[1:]) if len(parts) > 1 else ""
    links = profile.get("links") or {}

    if kind == "file":
        if "autofill" in sig:
            # Skip "Autofill from resume" inputs so async parser never wipes directly filled fields
            return "__SKIP__", None, None
        if any(k in sig for k in ("transcript", "grade", "academic", "additional")):
            if file_registry.get("transcript"):
                return None, "transcript", None
        if any(k in sig for k in ("cover letter", "cover_letter", "motivation")):
            return None, "cover_letter", None
        return None, "tailored_cv" if file_registry.get("tailored_cv") else "cv", None

    if kind == "checkbox":
        if any(k in sig for k in (
            "agree", "consent", "accurate", "privacy", "terms", "policy", "acknowledge", "confirm",
            "j'accepte", "accepte", "confidentialit", "lu et compris", "conditions", "déclare",
        )):
            return "true", None, None
        return None, None, None

    if kind == "checkbox_group":
        skills = [s.lower() for s in (profile.get("skills") or [])]
        skills_blob = " ".join(skills) + " " + (profile.get("summary") or "").lower()
        if "django" in skills_blob or "fastapi" in skills_blob:
            skills_blob += " python"
        if "next.js" in skills_blob or "nextjs" in skills_blob or "react" in skills_blob:
            skills_blob += " typescript javascript"
        if "spring" in skills_blob:
            skills_blob += " java"
        matched = [
            opt for opt in (f.get("options") or [])
            if opt.lower() in skills or re.search(rf"\b{re.escape(opt.lower())}\b", skills_blob)
        ]
        if matched:
            return "|".join(matched), None, None
        return None, None, None

    # Check core contact/identity fields before general QA patterns so labels like "Phone (include country code)" aren't misclassified
    if kind in ("text", "textarea"):
        if re.search(r"\b(first[_\s-]?name|given[_\s-]?name)\b", sig):
            return first_name, None, None
        if re.search(r"\b(last[_\s-]?name|family[_\s-]?name|surname)\b", sig):
            return last_name, None, None
        clean_lbl = re.sub(r"[\s*:\-]+$", "", (f.get("label") or "").strip().lower())
        if (
            clean_lbl in ("name", "full name", "your name", "legal name", "full legal name")
            or re.search(r"(?:^|\b)(?:_systemfield_name|full[_\s-]?legal[_\s-]?name|full[_\s-]?name)(?:\b|$)", sig)
        ) and "company" not in sig and "user" not in sig and "first" not in sig and "last" not in sig:
            return full_name, None, None
        if "email" in sig or f.get("type") == "email":
            return (profile.get("email") or "").strip(), None, None
        if any(k in sig for k in ("phone", "mobile", "whatsapp")) or f.get("type") == "tel":
            return (profile.get("phone") or "").strip(), None, None
        if "linkedin" in sig and "portfolio" in sig:
            return (links.get("linkedin") or links.get("portfolio") or "").strip(), None, None
        if "linkedin" in sig:
            return (links.get("linkedin") or "").strip(), None, None
        if "github" in sig:
            return (links.get("github") or "").strip(), None, None
        if any(k in sig for k in ("portfolio", "personal website", "website", "blog")) and not HONEYPOT_RE.match(f.get("name", "")):
            return (links.get("portfolio") or links.get("github") or "").strip(), None, None

    # Check QA Memory Bank next for screening questions (years of experience, sponsorship, timezone, notice, etc.)
    qa_val = match_qa_answer(f.get("label", "") or f.get("name", ""), kind, f.get("options") or [], qa_bank, profile)
    if qa_val is not None:
        return qa_val, None, None

    if kind == "select":
        opts = f.get("options") or []
        if any(k in sig for k in ("country", "where you live", "residence")) and not any(k in sig for k in ("phone", "country code")):
            chosen, mismatch = _pick_country_select_option(opts, profile)
            if mismatch:
                return None, None, f"Candidate country not in select list ({f['label'][:40]})"
            return chosen, None, None
        return None, None, None

    if kind in ("combobox", "custom_select"):
        if any(k in sig for k in ("location", "city", "country")) and not any(k in sig for k in ("phone", "country code")):
            return (qa_bank.get("country") or profile.get("location") or "").strip(), None, None
        return None, None, None

    if kind in ("text", "textarea"):
        if kind == "text" and any(k in sig for k in ("where are you based", "where are you located", "location", "city", "country")):
            loc = (profile.get("location") or "").strip()
            tz = (qa_bank.get("timezone") or profile.get("timezone") or "").strip()
            return (f"{loc} ({tz})" if (tz and tz.lower() not in loc.lower() and "based" in sig) else loc), None, None
        if "pronoun" in sig:
            return "he/him", None, None
        if "authorized to work" in sig and kind == "text":
            return (qa_bank.get("work_authorization") or profile.get("work_authorization") or f"Yes ({profile.get('location','')})").strip(), None, None
        if kind == "textarea" and re.search(
            r"(?:cover[\s_-]*letter|cover[\s_-]*note|add\s+cover|letter\s+of\s+motivation|motivation\s+letter|why\s+(?:are\s+you\s+interested|do\s+you\s+want\s+to\s+work|this\s+role))",
            sig,
        ):
            return "__COVER_LETTER_TEXT__", "cover_letter", None

    return None, None, None


def _dispatch_react_events(loc) -> None:
    """Ensure React/Formik/Vue controlled inputs see input + change + blur events."""
    try:
        loc.evaluate(
            """el => {
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                el.dispatchEvent(new Event('blur', { bubbles: true }));
            }"""
        )
    except Exception:
        pass


def _portal_option_locators(target: Page | Frame) -> list[Any]:
    """Check both the target surface and its parent page (for iframe portals rendered on document.body)."""
    sel = '[role="option"], [class*="select__option"], [role="listbox"] li'
    locs = [target.locator(sel)]
    if isinstance(target, Frame) and target.page:
        locs.append(target.page.locator(sel))
    return locs


def _probe_custom_select_options(target: Page | Frame, fmeta: dict[str, Any]) -> list[str]:
    """Open an empty custom_select / combobox briefly to read its actual dropdown choices for the LLM."""
    if fmeta.get("options") or fmeta.get("kind") not in ("custom_select", "combobox"):
        return fmeta.get("options") or []
    loc = target.locator(f'[data-ff-id="{fmeta["idx"]}"]').first
    if loc.count() == 0:
        return []
    found: list[str] = []
    seen: set[str] = set()
    try:
        _safe_scroll(loc)
        _safe_click(loc, timeout=2500)
        target.wait_for_timeout(280)
        for opt_loc in _portal_option_locators(target):
            cnt = min(opt_loc.count(), 35)
            for i in range(cnt):
                try:
                    item = opt_loc.nth(i)
                    if not item.is_visible():
                        continue
                    txt = re.sub(r"\s+", " ", (item.inner_text() or "").strip())
                    if txt and txt.lower() not in seen:
                        seen.add(txt.lower())
                        found.append(txt[:80])
                except Exception:
                    continue
            if found:
                break
        try:
            (target.page if isinstance(target, Frame) else target).keyboard.press("Escape")
            target.wait_for_timeout(120)
        except Exception:
            pass
    except Exception:
        pass
    if found:
        fmeta["options"] = found[:30]
    return found[:30]


def _select_portal_option(target: Page | Frame, val: str) -> str | None:
    """Pick the best matching option from an open React-Select / ARIA listbox portal."""
    want = val.strip().lower()
    locs = _portal_option_locators(target)
    # Pass 1: exact match
    for opt_loc in locs:
        count = min(opt_loc.count(), 40)
        for i in range(count):
            item = opt_loc.nth(i)
            if not item.is_visible():
                continue
            txt = (item.inner_text() or "").strip()
            if txt.lower() == want:
                item.click()
                return txt
    # Pass 2: substring match
    for opt_loc in locs:
        count = min(opt_loc.count(), 40)
        for i in range(count):
            item = opt_loc.nth(i)
            if not item.is_visible():
                continue
            txt = (item.inner_text() or "").strip()
            if want in txt.lower() or txt.lower() in want:
                item.click()
                return txt
    # Pass 3: "Somewhere else" / "Other" fallback if country-like
    for fb in ("somewhere else", "other", "worldwide"):
        for opt_loc in locs:
            count = min(opt_loc.count(), 40)
            for i in range(count):
                item = opt_loc.nth(i)
                if not item.is_visible():
                    continue
                txt = (item.inner_text() or "").strip()
                if fb in txt.lower():
                    item.click()
                    return txt
    return None


def _safe_scroll(loc) -> None:
    """Instant JS scroll that never hangs 30s waiting for Greenhouse/React iframe stability."""
    try:
        loc.evaluate("el => el.scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' })", timeout=3000)
    except Exception:
        pass


def _safe_click(loc, timeout: int = 5000) -> None:
    try:
        loc.click(timeout=timeout)
    except Exception:
        loc.click(force=True, timeout=timeout)


def _safe_fill(loc, val: str, timeout: int = 4000) -> None:
    try:
        loc.fill(val, timeout=timeout)
        return
    except Exception:
        pass
    try:
        loc.fill(val, force=True, timeout=timeout)
        return
    except Exception:
        pass
    # Last-resort React/Formik-compatible native value setter (never hangs on shifting Greenhouse iframes)
    loc.evaluate(
        """(el, v) => {
            const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
            if (setter) setter.call(el, v); else el.value = v;
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            el.dispatchEvent(new Event('blur', { bubbles: true }));
        }""",
        val,
        timeout=3000,
    )


def _apply_field_value(
    target: Page | Frame,
    fmeta: dict[str, Any],
    val: str,
    file_role: str,
    file_registry: dict[str, str],
    log_cb: Callable[[str, str], None],
) -> bool:
    fidx = fmeta["idx"]
    loc = target.locator(f'[data-ff-id="{fidx}"]').first
    if loc.count() == 0:
        return False
    kind = fmeta["kind"]

    try:
        if kind == "file":
            if file_role == "cover_letter":
                path = file_registry.get("cover_letter", "")
            elif file_role == "transcript":
                path = file_registry.get("transcript", "")
            else:
                path = file_registry.get(file_role) or file_registry.get("tailored_cv") or file_registry.get("cv") or ""
            if path and Path(path).is_file():
                loc.set_input_files(path, timeout=8000)
                log_cb("OBS", f"Uploaded {Path(path).name} into '{fmeta['label'][:45]}'")
                return True
            return False

        if kind in ("text", "textarea"):
            if not val:
                return False
            _safe_scroll(loc)
            _safe_fill(loc, val)
            _dispatch_react_events(loc)
            # Verify React controlled state / maxlength did not wipe or truncate phone values
            try:
                cur = loc.input_value(timeout=1500)
                if not cur.strip():
                    _safe_click(loc, timeout=3000)
                    loc.press_sequentially(val, delay=10, timeout=8000)
                    _dispatch_react_events(loc)
                elif ("phone" in (fmeta.get("label") or "").lower() or fmeta.get("type") in ("tel", "phone")) and val.startswith("+") and len(cur.strip()) < len(val.replace(" ", "")) - 2:
                    # Input maxlength likely rejected country prefix (e.g. Keka phone field); retry local digits
                    local_digits = re.sub(r"^\+\d{1,3}\s*", "", val).strip()
                    if local_digits:
                        _safe_fill(loc, local_digits)
                        _dispatch_react_events(loc)
            except Exception:
                pass
            log_cb("OBS", f"Filled '{fmeta['label'][:40]}' = {val[:50]!r}")
            # LinkedIn / ATS city inputs are often typeahead autocompletes that require clicking an option
            if any(k in (fmeta.get("label") or "").lower() for k in ("location", "city")):
                try:
                    target.wait_for_timeout(600)
                    picked_loc = _select_portal_option(target, val) or _select_portal_option(target, val.split(",")[0].strip())
                    if picked_loc:
                        log_cb("OBS", f"Selected typeahead option for '{fmeta['label'][:35]}' = {picked_loc!r}")
                except Exception:
                    pass
            return True

        if kind == "custom_select":
            if not val:
                return False
            _safe_scroll(loc)
            _safe_click(loc)
            target.wait_for_timeout(350)
            # If searchable React-Select has an inner input, type to filter
            inner_inp = loc.locator("input").first
            if inner_inp.count() > 0:
                try:
                    _safe_fill(inner_inp, val, timeout=4000)
                    target.wait_for_timeout(350)
                except Exception:
                    pass
            picked = _select_portal_option(target, val)
            if not picked and inner_inp.count() > 0 and "," in val:
                try:
                    _safe_fill(inner_inp, val.split(",")[-1].strip(), timeout=4000)
                    target.wait_for_timeout(350)
                    picked = _select_portal_option(target, val.split(",")[-1].strip())
                except Exception:
                    pass
            if picked:
                log_cb("OBS", f"Selected custom dropdown '{fmeta['label'][:35]}' = {picked!r}")
                return True
            return False

        if kind == "combobox":
            if not val:
                return False
            _safe_scroll(loc)
            _safe_click(loc)
            picked = None
            for q in (val, val.split(",")[-1].strip()):
                if not q:
                    continue
                _safe_fill(loc, q, timeout=5000)
                target.wait_for_timeout(700)
                picked = _select_portal_option(target, q)
                if picked:
                    break
            log_cb("OBS", f"Selected combobox '{fmeta['label'][:40]}' = {(picked or val)!r}")
            return True

        if kind == "select":
            if not val:
                return False
            _safe_scroll(loc)
            opts = fmeta.get("options") or []
            matched = next((o for o in opts if o.lower() == val.lower()), None) or next((o for o in opts if val.lower() in o.lower()), None)
            if not matched:
                return False
            try:
                loc.select_option(label=matched, timeout=5000)
            except Exception:
                loc.select_option(label=matched, force=True, timeout=5000)
            _dispatch_react_events(loc)
            log_cb("OBS", f"Selected dropdown '{fmeta['label'][:35]}' = {matched!r}")
            return True

        if kind == "checkbox":
            if val.lower() in ("true", "yes", "1", "checked"):
                _safe_scroll(loc)
                is_checked = bool(
                    loc.evaluate("el => el.getAttribute('role') === 'checkbox' ? el.getAttribute('aria-checked') === 'true' : !!el.checked")
                )
                if not is_checked:
                    try:
                        if loc.evaluate("el => el.tagName.toLowerCase() === 'input'"):
                            loc.check(force=True, timeout=4000)
                        else:
                            loc.click(timeout=4000)
                    except Exception:
                        # Styled offscreen checkboxes (e.g. LinkedIn Easy Apply / Radix UI) require JS/label click
                        loc.evaluate(
                            """el => {
                                const id = el.id;
                                const lbl = id ? document.querySelector(`label[for="${CSS.escape(id)}"]`) : el.closest('label');
                                if (lbl) lbl.click();
                                const cur = el.getAttribute('role') === 'checkbox' ? el.getAttribute('aria-checked') === 'true' : !!el.checked;
                                if (!cur) el.click();
                            }"""
                        )
                log_cb("OBS", f"Checked '{fmeta['label'][:45]}'")
                return True
            return False

        if kind == "checkbox_group":
            if not val or not fmeta.get("name"):
                return False
            wanted = [x.strip().lower() for x in val.split("|") if x.strip()]
            boxes = target.locator(f'input[type="checkbox"][name="{fmeta["name"]}"]')
            opts = fmeta.get("options") or []
            checked_any = []
            for k, opt_txt in enumerate(opts):
                if any(w == opt_txt.lower() or w in opt_txt.lower() or opt_txt.lower() in w for w in wanted):
                    if boxes.count() > k and not boxes.nth(k).is_checked():
                        boxes.nth(k).check(force=True, timeout=5000)
                    checked_any.append(opt_txt)
            if checked_any:
                log_cb("OBS", f"Checked options {checked_any} for '{fmeta['label'][:35]}'")
                return True
            return False

        if kind == "radio":
            if not val:
                return False
            opts = fmeta.get("options") or []
            match_i = next((k for k, o in enumerate(opts) if o.lower() == val.lower()), None)
            if match_i is None:
                match_i = next((k for k, o in enumerate(opts) if val.lower() in o.lower() or o.lower() in val.lower()), 0)
            if fmeta.get("name"):
                radios = target.locator(f'input[type="radio"][name="{fmeta["name"]}"]')
                if radios.count() > match_i:
                    radios.nth(match_i).check(force=True, timeout=5000)
                    log_cb("OBS", f"Selected radio '{opts[match_i] if match_i < len(opts) else val}' for '{fmeta['label'][:35]}'")
                    return True
            role_radios = loc.locator('[role="radio"]')
            if role_radios.count() > match_i:
                _safe_click(role_radios.nth(match_i), timeout=5000)
                log_cb("OBS", f"Selected radio '{opts[match_i] if match_i < len(opts) else val}' for '{fmeta['label'][:35]}'")
                return True
            return False

        if kind == "button_choice":
            if not val:
                return False
            btn = loc.get_by_role("button", name=re.compile(re.escape(val), re.I)).first
            if btn.count() > 0:
                _safe_click(btn, timeout=5000)
                log_cb("OBS", f"Selected '{val}' for '{fmeta['label'][:40]}'")
                return True
            return False
    except Exception as exc:
        log_cb("ERROR", f"Field '{fmeta['label'][:35]}' error: {exc}")
    return False


def _resolve_form_surface(page: Page) -> tuple[Page | Frame, dict[str, Any]]:
    info = inspect_form(page)
    if info["fields"]:
        return page, info
    for fr in page.frames:
        if fr == page.main_frame:
            continue
        u = (fr.url or "").lower()
        if any(k in u for k in ("ashby", "greenhouse", "lever", "recruitee", "workable", "typeform", "tally", "airtable", "forms", "workday")):
            try:
                finfo = inspect_form(fr)
                if finfo["fields"]:
                    return fr, finfo
            except Exception:
                pass
    return page, info


OPEN_QA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "thought": {"type": "string"},
        "relation_to_previous": {"type": "string"},
        "skip": {"type": "boolean"},
        "project_used": {"type": "string"},
        "answer": {"type": "string"},
    },
    "required": ["thought", "answer"],
}


def _build_form_context_map(
    fields: list[dict[str, Any]],
    live_values: dict[int, str],
    focus_idx: int | None = None,
    max_chars: int = 850,
) -> str:
    """Summarize form fields & their live values so the model sees cross-field relationships."""
    lines: list[str] = []
    # Prioritize fields near focus_idx if long, while always keeping filled/neighboring fields
    ordered = list(fields)
    if focus_idx is not None and len(ordered) > 12:
        pos = next((i for i, f in enumerate(ordered) if f.get("idx") == focus_idx), 0)
        lo = max(0, pos - 5)
        hi = min(len(ordered), pos + 4)
        ordered = ordered[lo:hi]
    for f in ordered:
        idx = f.get("idx")
        lbl = re.sub(r"\s+", " ", str(f.get("label") or f.get("name") or f"field_{idx}")).strip()[:62]
        val = live_values.get(idx)
        if val is None:
            val = str(f.get("value") or ("checked" if f.get("checked") else "")).strip()
        val_disp = (val[:45] + "...") if len(val) > 45 else (val or "<empty>")
        req = "*" if f.get("required") else ""
        mark = " <-- CURRENT" if focus_idx is not None and idx == focus_idx else ""
        lines.append(f"[{idx}] {lbl}{req} ({f.get('kind','')}) = {val_disp}{mark}")
    out = "\n".join(lines)
    return out[:max_chars]


def _classify_open_question(question: str, prev_label: str = "") -> str:
    """Classify an open-ended question so we never inject project essays into irrelevant/logistical boxes."""
    q_low = (question or "").lower().strip()
    p_low = (prev_label or "").lower().strip()

    is_tech_or_proj = bool(
        re.search(
            r"\b(?:project|built|build|code|coding|architect|system|scale|scaling|bug|debug|incident|"
            r"challenge|problem|stack|framework|database|api|backend|frontend|devops|cloud|ai|llm|rag|"
            r"accomplish|impressive|proud|exceptional|hacked|experience\s+(?:with|in))\b",
            q_low,
        )
    )
    if re.search(
        r"(?:if\s+other|please\s+specify|visa|sponsor|work\s+authori|relocat|time\s*zone|working\s+hours|"
        r"notice\s+period|when\s+can\s+you\s+start|availability|earliest\s+start|salary|compensation|"
        r"how\s+(?:did\s+you\s+hear|you\s+heard)|referral|accommodation|languages?\s+(?:spoken|speak)|"
        r"anything\s+else|additional\s+(?:info|information|notes|comments))",
        q_low,
    ) and not is_tech_or_proj:
        return "logistics"

    if re.search(r"^(?:explain|provide\s+details|more\s+details|specify)\b", q_low) and any(
        k in p_low for k in ("hear", "referral", "visa", "sponsor", "relocat", "notice", "salary", "gender", "race", "veteran", "disability")
    ):
        return "logistics"

    if re.search(r"\b(?:what\s+excites|why\s+(?:do\s+you\s+want|are\s+you\s+interested|this\s+role)|what\s+interests\s+you)\b", q_low):
        return "company_fit"

    return "engineering"


def _is_open_ended_field(f: dict[str, Any]) -> bool:
    """Return True when a field expects a prose answer rather than a short key-value/option mapping."""
    if f.get("kind") == "textarea":
        return True
    if f.get("kind") == "text":
        lbl = str(f.get("label") or "").strip()
        if len(lbl) >= 42 and re.search(r"(?:describe|tell us|explain|why|how|what.*built|problem|challenge|experience with|project|accomplish|proud)", lbl, re.I):
            return True
    return False


def _format_project_brief(p: dict[str, Any]) -> str:
    title = str(p.get("title") or "").strip()
    stack = str(p.get("stack") or "").strip()
    bullets = " ".join(str(b).strip() for b in (p.get("bullets") or [])[:2] if str(b).strip())
    head = f"{title} ({stack})" if stack else title
    return f"{head}: {bullets}".strip(": ")


def _answer_open_ended_question(
    question: str,
    company_name: str,
    role_title: str,
    header_context: str,
    profile: dict[str, Any],
    qa_bank: dict[str, Any],
    llm: LLM,
    used_project_titles: set[str],
    prev_field: dict[str, Any] | None = None,
    is_required: bool = True,
    form_context: str = "",
    form_thinking: bool = True,
    log_cb: Callable[[str, str], None] | None = None,
) -> tuple[str, int]:
    """Generate a reasoned, context-appropriate, non-generic answer using live cross-field awareness."""
    prev_label = str((prev_field or {}).get("label") or "").strip()
    prev_val = str((prev_field or {}).get("value") or "").strip()
    q_kind = _classify_open_question(question, prev_label=prev_label)

    yoe = qa_bank.get("years_of_experience_num", 2)
    tz = qa_bank.get("timezone") or profile.get("timezone") or "UTC"
    loc = profile.get("location") or qa_bank.get("country") or ""
    skills_str = ", ".join(str(s) for s in (profile.get("skills") or [])[:32])
    prev_ctx = f"PREVIOUS FIELD ON FORM: '{prev_label}' (live value: '{prev_val or 'filled/checked'}')\n" if prev_label else ""
    form_map_block = f"FORM FIELDS & LIVE VALUES SO FAR:\n{form_context}\n\n" if form_context else ""

    def _emit_thought(thought_txt: str) -> None:
        clean_t = re.sub(r"\s+", " ", str(thought_txt or "")).strip()
        if clean_t and log_cb:
            log_cb("OBS", f"[THINK] '{question[:35]}': {clean_t[:180]}")

    if q_kind == "logistics":
        q_low = (question or "").lower()
        sys_prompt = (
            "Before answering, write concise reasoning in 'thought' and 'relation_to_previous' checking how this field relates to earlier fields on the form.\n"
            "Then answer this exact logistics/follow-up question in 1 concise, factual first-person sentence.\n"
            "If this is an optional follow-up ('If other, please specify', 'Anything else') that is already covered by a previous field or unneeded, set skip=true and answer=''.\n"
            'Return JSON: {"thought": "...", "relation_to_previous": "...", "skip": false, "answer": "..."}.'
        )
        user_prompt = (
            f"TARGET ROLE: {role_title} at {company_name}\n"
            f"QUESTION ({'REQUIRED' if is_required else 'OPTIONAL'}): {question}\n"
            + prev_ctx
            + form_map_block
            + f"CANDIDATE LOGISTICS: Location={loc} ({tz}) | WorkAuth={qa_bank.get('work_authorization', profile.get('work_authorization', ''))} | "
            f"Notice={qa_bank.get('notice_period', 'Immediately available')} | YoE={yoe} yrs | "
            f"Languages={qa_bank.get('languages_spoken', 'English')} | Referral={qa_bank.get('how_did_you_hear', 'Company career page')}\n\n"
            "RULES:\n"
            "1. In 'thought', explicitly verify whether PREVIOUS FIELD / FORM FIELDS already answered this question.\n"
            "2. Answer ONLY what the QUESTION asks. Do NOT mention software projects or technical implementations unless explicitly asked.\n"
            "3. If QUESTION is 'If other, please specify' and PREVIOUS FIELD already selected a specific answer (like LinkedIn) or the question is optional and unneeded, set skip=true and answer=''.\n"
            "4. Respond in the same language as QUESTION."
        )
        fallback_ans = ""
        if is_required:
            if any(k in q_low for k in ("visa", "sponsor", "authori", "relocat")):
                fallback_ans = str(qa_bank.get("work_authorization") or f"Based in {loc} ({tz}), available for remote collaboration.")
            elif any(k in q_low for k in ("notice", "start", "availab")):
                fallback_ans = str(qa_bank.get("notice_period") or "Immediately available.")
            elif any(k in q_low for k in ("hear", "referral", "specify")):
                fallback_ans = str(qa_bank.get("how_did_you_hear") or "LinkedIn / Company career page")
        try:
            res = llm.ask(system=sys_prompt, user=user_prompt, schema=OPEN_QA_SCHEMA, max_tokens=(560 if form_thinking else 280), temperature=0.1, num_ctx=(4096 if (form_thinking and model_supports_thinking(llm.base_url, llm.model)) else 3072), think=form_thinking)
            _emit_thought(res.get("thought") or llm.last_thinking)
            if res.get("skip") and not is_required:
                return "", 100
            ans = str(res.get("answer") or "").strip()
            if not ans or re.search(r"^(?:qa\s*facts|target\s*role|candidate\s*logistics)\s*:", ans, re.I):
                ans = fallback_ans
            if not ans:
                return "", 100
            h = humanize_text(ans, kind="answer", llm=None, profile=profile, qa_bank=qa_bank, max_rewrites=0)
            return h["text"], int(h["score"])
        except Exception as exc:
            if log_cb:
                log_cb("INFO", f"Note: logistics fallback for '{question[:35]}' ({exc})")
            return fallback_ans, 100

    if q_kind == "company_fit":
        sys_prompt = (
            "Reason in 'thought' first: analyze what specific product/engineering problem this company works on (from COMPANY CONTEXT) and which specific project/skills from the candidate match it.\n"
            "Then write a direct, specific, grounded 2-3 sentence answer in 'answer' (avoid generic praise or filler).\n"
            "Return JSON: {\"thought\":\"...\",\"relation_to_previous\":\"...\",\"skip\":false,\"project_used\":\"...\",\"answer\":\"...\"}."
        )
        user_prompt = (
            f"COMPANY: {company_name} | ROLE: {role_title}\n"
            f"COMPANY CONTEXT: {header_context[:650]}\n"
            f"QUESTION: {question}\n"
            + form_map_block
            + f"CANDIDATE SUMMARY: {str(profile.get('summary') or '')[:320]}\n"
            f"VERIFIED SKILLS: {skills_str}\n\n"
            "RULES: Speak directly in 1st person ('I ...'). Reference concrete technical overlap with the company/role — "
            "zero generic flattery or AI buzzwords (delve, leverage, showcase, robust, thrilled, excited). Same language as QUESTION."
        )
        fallback_ans = f"I work primarily with {skills_str[:80]} and want to apply that full-stack experience to {company_name}'s {role_title} team."
        try:
            res = llm.ask(system=sys_prompt, user=user_prompt, schema=OPEN_QA_SCHEMA, max_tokens=(780 if form_thinking else 400), temperature=0.25, num_ctx=(4096 if (form_thinking and model_supports_thinking(llm.base_url, llm.model)) else 3072), think=form_thinking)
            _emit_thought(res.get("thought") or llm.last_thinking)
            ans = str(res.get("answer") or "").strip()
            if not ans or len(ans) < 25:
                ans = fallback_ans
            h = humanize_text(ans, kind="answer", llm=llm, profile=profile, qa_bank=qa_bank, max_rewrites=1)
            log_pending_qa(question, h["text"])
            return h["text"], int(h["score"])
        except Exception as exc:
            if log_cb:
                log_cb("INFO", f"Note: company-fit fallback for '{question[:35]}' ({exc})")
            return fallback_ans, 100

    # Kind == "engineering": technical projects, bugs/incidents, architecture & achievements
    role_ctx = f"{company_name} {role_title} {header_context[:400]}"
    top_projs = rank_projects_for_question(question, profile, role_context=role_ctx, exclude_titles=used_project_titles, limit=3)
    if not top_projs:
        top_projs = rank_projects_for_question(question, profile, role_context=role_ctx, exclude_titles=None, limit=3)

    proj_lines = [f"{idx}. {_format_project_brief(p)}" for idx, p in enumerate(top_projs, 1)]
    sys_prompt = (
        "Think carefully in 'thought' first: identify the exact engineering angle asked (debugging, architecture, trade-offs, scale, API, AI, ownership), "
        "check 'FORM FIELDS & LIVE VALUES SO FAR' so you don't repeat an already-covered story unnecessarily, and pick the best matching verified project.\n"
        "Then write a specific, natural, first-person engineering answer (2-4 concrete sentences) — NEVER generic boilerplate.\n"
        'Return JSON: {"thought": "...", "relation_to_previous": "...", "skip": false, "project_used": "...", "answer": "..."}.'
    )
    user_prompt = (
        f"TARGET ROLE: {role_title} at {company_name}\n"
        f"QUESTION: {question}\n\n"
        + form_map_block
        + f"TOP MATCHING CANDIDATE PROJECTS (pick the exact best fit; avoid repeating: {sorted(used_project_titles)[:4]}):\n"
        + ("\n".join(proj_lines) or str(profile.get("summary") or ""))
        + f"\nVERIFIED SKILLS ONLY: {skills_str}\n"
        f"BACKGROUND: {yoe} years experience | Location: {loc} ({tz})\n\n"
        "STRICT RULES:\n"
        "1. Answer the exact question directly in 1st person ('I ...'). Never echo labels like 'TARGET ROLE:' or 'VERIFIED SKILLS:'.\n"
        "2. Stay 100% inside the chosen project's exact stack and VERIFIED SKILLS above. Never mix databases/frameworks across projects.\n"
        "3. If asked about a bug, incident, trade-off, or challenge, explain a concrete engineering problem & fix tied to the chosen project's stack.\n"
        "4. If the question asks for a language or tool NOT listed in VERIFIED SKILLS, honestly state you have not used that specific tool in production yet, then connect to the closest verified skill you do have.\n"
        "5. Respond in the same language as the QUESTION. Keep prose crisp and human (no buzzwords like delve, leverage, showcase, robust, utilize)."
    )

    fallback_ans = _format_project_brief(top_projs[0]) if top_projs else (qa_bank.get("proud_project_story") or str(profile.get("summary") or ""))
    raw_ans = ""
    chosen_title = str(top_projs[0].get("title") or "").strip() if top_projs else ""
    try:
        res = llm.ask(
            system=sys_prompt,
            user=user_prompt,
            schema=OPEN_QA_SCHEMA,
            max_tokens=(1024 if form_thinking else 520),
            temperature=0.25,
            num_ctx=(4096 if (form_thinking and model_supports_thinking(llm.base_url, llm.model)) else 3072),
            think=form_thinking,
        )
        _emit_thought(res.get("thought") or llm.last_thinking)
        if res.get("skip") and not is_required and not any(k in (question or "").lower() for k in ("why", "project", "describe", "tell us", "experience")):
            return "", 100
        raw_ans = str(res.get("answer") or "").strip()
        if res.get("project_used"):
            cand_used = str(res["project_used"]).strip()
            for p in top_projs:
                pt = str(p.get("title") or "").strip()
                if pt and (cand_used.lower() in pt.lower() or pt.lower() in cand_used.lower()):
                    chosen_title = pt
                    break
    except Exception as exc:
        if log_cb:
            log_cb("INFO", f"Note: engineering answer fallback for '{question[:35]}' ({exc})")
        raw_ans = ""

    # Guard against degenerate or metadata-echoing answers from tiny models
    if not raw_ans or len(raw_ans) < 25 or re.search(r"^(?:qa\s*facts|verified\s*skills|best\s*matching|target\s*role)\s*:", raw_ans, re.I):
        raw_ans = f"In {chosen_title}, I worked on {fallback_ans}." if chosen_title and chosen_title.lower() not in fallback_ans.lower() else fallback_ans

    if chosen_title:
        used_project_titles.add(chosen_title)

    h = humanize_text(raw_ans, kind="answer", llm=llm, profile=profile, qa_bank=qa_bank, max_rewrites=1)
    log_pending_qa(question, h["text"])
    return h["text"], int(h["score"])


def _field_signature(f: dict[str, Any]) -> str:
    return f"{f.get('kind','')}|{f.get('name','')}|{f.get('id','')}|{f.get('label','')[:60]}".lower()


def fill_current_form(
    page: Page,
    base_url: str,
    model: str,
    api_key: str,
    file_registry: dict[str, str],
    auto_submit: bool,
    pause_cb: Callable[[str, str], bool],
    log_cb: Callable[[str, str], None],
    humanize_rules: str = "",
    tailor_docs: bool = True,
    outputs_dir: Path | None = None,
    halt_mode: str = "pause",
    writer_model: str = "",
    company_hint: str = "",
    role_hint: str = "",
    jd_hint: str = "",
    form_thinking: bool | None = None,
) -> dict[str, Any]:
    """Inspect and fill an application form with deterministic + QA Bank + LLM reasoning + conditional re-scan + ATS CV tailoring."""
    if form_thinking is None:
        form_thinking = os.getenv("LLM_FORM_THINK", "1").strip().lower() not in ("0", "false", "no", "off")
    body_low = (page.title() + "\n" + (page.inner_text("body")[:800] if page.locator("body").count() else "")).lower()
    if any(k in body_low for k in ("attention required!", "sorry, you have been blocked", "verify you are human")):
        return {"ok": False, "reason": "Blocked by Cloudflare/anti-bot gate on target page (never bypassing).", "filled_count": 0}

    profile = load_profile()
    manifest = load_manifest()
    qa_bank = load_qa_bank(profile=profile)
    profile_brief = format_profile_for_prompt(profile, manifest)
    writer_llm = LLM(base_url, writer_model or model, api_key)

    # Wait for React/Ashby/Greenhouse/Lever SPAs to hydrate their form controls before inspecting!
    try:
        page.wait_for_selector("input:not([type='hidden']), textarea, select, iframe", timeout=7000)
    except Exception:
        pass
    page.wait_for_timeout(600)

    target_surface, form_info = _resolve_form_surface(page)
    if not form_info["fields"]:
        start_btn = _find_next_step_button(target_surface)
        if start_btn:
            log_cb("STEP", f"Clicking entry button '{start_btn.inner_text().strip()}' on {page.url}")
            start_btn.click()
            page.wait_for_timeout(1000)
            # Wait for React/Ashby/Greenhouse/Lever SPAs to hydrate their form controls before inspecting!
    try:
        page.wait_for_selector("input:not([type='hidden']), textarea, select, iframe", timeout=7000)
    except Exception:
        pass
    page.wait_for_timeout(600)

    target_surface, form_info = _resolve_form_surface(page)

    if not form_info["fields"]:
        return {"ok": False, "reason": "No application form fields found on this page.", "filled_count": 0}

    total_filled = 0
    raw_title = (form_info.get("title") or "").strip()
    generic_seg = re.compile(r"^(apply(\s+now)?|application|careers?|jobs?|job\s+openings?|remote|home)$", re.I)
    title_parts = [p.strip() for p in re.split(r"\s*[|—–]\s*|\s+-\s+", raw_title) if p.strip() and not generic_seg.match(p.strip())]
    host_fallback = re.sub(r"\..*$", "", (re.search(r"https?://(?:www\.)?([^/]+)", page.url or "") or [None, "TargetCompany"])[1])
    company_name = company_hint.strip() or (title_parts[0][:50] if title_parts else (host_fallback or "TargetCompany"))
    hdr = str(form_info.get("headerText") or "")
    inferred_role = ""
    if not role_hint.strip():
        m_role = re.search(r"(?:Remote\s*\|\s*)?([A-Za-z0-9./+#,&\-\s]{4,70}?(?:Engineer|Developer|Architect|Programmer|Lead|Intern))\b", hdr)
        if m_role:
            inferred_role = m_role.group(1).strip()
    role_title = role_hint.strip() or inferred_role or "Software Engineer"
    ats_score_pct = 0.0
    humanize_score = 100
    tailored_cv_path = file_registry.get("tailored_cv", "")
    cover_letter_path = file_registry.get("cover_letter", "")
    used_project_titles: set[str] = set()

    # Pre-generate ATS-optimized tailored CV ONCE per job (skip if Stage 2 already passed tailored_cv)
    already_has_tailored = bool(tailored_cv_path and Path(tailored_cv_path).is_file())
    if tailor_docs and not already_has_tailored and not file_registry.get("_tailored_for_" + page.url):
        has_file_input = any(f["kind"] == "file" for f in form_info["fields"])
        if has_file_input:
            try:
                jd_blob = jd_hint or form_info.get("headerText", "")
                cv_res = tailor_cv_for_job(
                    company=company_name,
                    role_title=role_title,
                    jd_text=jd_blob,
                    llm=writer_llm,
                    profile=profile,
                    qa_bank=qa_bank,
                    output_dir=outputs_dir,
                )
                file_registry["tailored_cv"] = cv_res["pdf_path"]
                file_registry["_tailored_for_" + page.url] = "1"
                tailored_cv_path = cv_res["pdf_path"]
                ats_score_pct = float(cv_res.get("ats_score_pct") or 0.0)
                humanize_score = min(humanize_score, int(cv_res.get("humanize_score") or 100))
                log_cb(
                    "DOC",
                    f"ATS-Tailored CV PDF: {cv_res['filename']} (ATS {ats_score_pct:.0f}%, Humanize {cv_res['humanize_score']}/100, {cv_res['pages']}p)",
                )
            except Exception as exc:
                log_cb("ERROR", f"ATS CV tailoring skipped (using base CV): {exc}")

    # Multi-step wizard loop (up to 8 wizard pages; each page runs up to 2 passes for conditional fields)
    for step_num in range(1, 9):
        seen_sigs_this_step: set[str] = set()
        for cond_pass in range(2):
            target_surface, form_info = _resolve_form_surface(page)
            fields = form_info["fields"]
            if not fields:
                break

            unfilled_fields: list[dict[str, Any]] = []
            for f in fields:
                sig = _field_signature(f)
                if cond_pass > 0 and sig in seen_sigs_this_step:
                    continue
                seen_sigs_this_step.add(sig)
                if f["kind"] in ("text", "textarea", "combobox", "custom_select", "select") and f.get("value"):
                    continue
                if f["kind"] in ("checkbox", "radio", "checkbox_group") and f.get("checked"):
                    continue
                unfilled_fields.append(f)

            if not unfilled_fields:
                break
            if cond_pass > 0:
                log_cb("INFO", f"Conditional re-scan found {len(unfilled_fields)} newly revealed field(s).")

            # Pass A: Deterministic + QA Memory Bank pre-fill (tracking live filled values for cross-field reasoning)
            need_llm: list[dict[str, Any]] = []
            live_values: dict[int, str] = {}
            for _pf in fields:
                _iv = str(_pf.get("value") or "").strip()
                if _iv:
                    live_values[_pf["idx"]] = _iv
                elif _pf.get("checked"):
                    live_values[_pf["idx"]] = "checked"
            prev_by_idx = {fields[k]["idx"]: (fields[k - 1] if k > 0 else {}) for k in range(len(fields))}
            for f in unfilled_fields:
                prev_f = prev_by_idx.get(f["idx"]) or {}
                f_lbl_low = str(f.get("label") or "").strip().lower()
                if re.search(r"(?:if\s+other|please\s+specify(?:\s+below)?|other\s*\(?specify)", f_lbl_low):
                    prev_lbl_low = str(prev_f.get("label") or "").lower()
                    if any(k in prev_lbl_low for k in ("hear", "referral", "find us", "discover")):
                        # Specific source like LinkedIn was already selected; skip optional "If other" or fill cleanly if required
                        if not f.get("required"):
                            live_values[f["idx"]] = "<skipped: already answered in previous field>"
                            continue
                        spec_val = str(qa_bank.get("how_did_you_hear") or "LinkedIn / Company career page")
                        if _apply_field_value(target_surface, f, spec_val, "cv", file_registry, log_cb):
                            live_values[f["idx"]] = spec_val
                            total_filled += 1
                            continue
                    elif not f.get("required"):
                        live_values[f["idx"]] = "<skipped optional follow-up>"
                        continue
                val, frole, warn = _deterministic_value_for_field(f, profile, file_registry, qa_bank)
                if warn:
                    log_cb("INFO", f"[WARNING] {warn}")
                if val == "__SKIP__":
                    live_values[f["idx"]] = "<skipped>"
                    continue
                if val is not None or frole is not None:
                    if frole == "cover_letter" and not file_registry.get("cover_letter"):
                        cl_res = None
                        try:
                            cl_res = tailor_cover_letter_for_job(
                                company=company_name,
                                role_title=role_title,
                                jd_text=jd_hint or form_info.get("headerText", ""),
                                llm=writer_llm if tailor_docs else None,
                                profile=profile,
                                qa_bank=qa_bank,
                                output_dir=outputs_dir,
                            )
                        except Exception as exc:
                            log_cb("INFO", f"Cover letter LLM fallback ({exc}); building fast verified cover letter...")
                            try:
                                cl_res = tailor_cover_letter_for_job(
                                    company=company_name,
                                    role_title=role_title,
                                    jd_text=jd_hint or form_info.get("headerText", ""),
                                    llm=None,
                                    profile=profile,
                                    qa_bank=qa_bank,
                                    output_dir=outputs_dir,
                                )
                            except Exception as exc2:
                                log_cb("ERROR", f"Cover letter generation failed: {exc2}")
                        if cl_res:
                            if cl_res.get("pdf_path"):
                                file_registry["cover_letter"] = cl_res["pdf_path"]
                                cover_letter_path = cl_res["pdf_path"]
                            if cl_res.get("body"):
                                file_registry["_cover_letter_text"] = cl_res["body"]
                            humanize_score = min(humanize_score, int(cl_res.get("humanize_score") or 100))
                            if f["kind"] == "file" and cl_res.get("filename"):
                                log_cb("DOC", f"Humanized Cover Letter PDF: {cl_res['filename']} ({cl_res['humanize_score']}/100)")
                    if val == "__COVER_LETTER_TEXT__":
                        val = file_registry.get("_cover_letter_text") or (
                            f"Hi {company_name} team — I am applying for {role_title}. "
                            f"{(qa_bank.get('proud_project_story') or '')}"
                        ).strip()
                        log_cb("DOC", f"Humanized Cover Letter text prepared for '{f['label'][:40]}'")
                    if _apply_field_value(target_surface, f, val or "", frole or "cv", file_registry, log_cb):
                        live_values[f["idx"]] = (val or frole or "uploaded")[:80]
                        total_filled += 1
                        continue
                need_llm.append(f)

            # Pass B1: Answer open-ended prose questions individually with full live form context & reasoning
            struct_need_llm: list[dict[str, Any]] = []
            for f in need_llm:
                if _is_open_ended_field(f):
                    prev_raw = dict(prev_by_idx.get(f["idx"]) or {})
                    if prev_raw and prev_raw.get("idx") in live_values:
                        prev_raw["value"] = live_values[prev_raw["idx"]]
                    form_ctx_str = _build_form_context_map(fields, live_values, focus_idx=f["idx"])
                    ans_text, h_score = _answer_open_ended_question(
                        question=f.get("label") or f.get("placeholder") or f.get("name") or "Tell us about your work",
                        company_name=company_name,
                        role_title=role_title,
                        header_context=form_info.get("headerText", ""),
                        profile=profile,
                        qa_bank=qa_bank,
                        llm=writer_llm,
                        used_project_titles=used_project_titles,
                        prev_field=prev_raw,
                        is_required=bool(f.get("required")),
                        form_context=form_ctx_str,
                        form_thinking=bool(form_thinking),
                        log_cb=log_cb,
                    )
                    if not ans_text:
                        live_values[f["idx"]] = "<skipped>"
                        continue
                    humanize_score = min(humanize_score, h_score)
                    if _apply_field_value(target_surface, f, ans_text, "tailored_cv", file_registry, log_cb):
                        live_values[f["idx"]] = ans_text[:80]
                        total_filled += 1
                else:
                    clean_lbl = re.sub(r"[\s*:]+$", "", str(f.get("label") or "").strip().lower())
                    if re.fullmatch(r"(?:your\s+)?age", clean_lbl) and not (qa_bank.get("age") or profile.get("age")):
                        continue
                    if re.search(r"\b(?:minimum|desired|expected|current)\s+salary\b", clean_lbl) and not qa_bank.get("salary_expectation_usd"):
                        continue
                    struct_need_llm.append(f)

            # Pre-probe empty custom_select / combobox options so QA bank & LLM see real portal choices
            refined_struct_need: list[dict[str, Any]] = []
            for f in struct_need_llm:
                if f.get("kind") in ("custom_select", "combobox") and not f.get("options"):
                    probed_opts = _probe_custom_select_options(target_surface, f)
                    if probed_opts:
                        qa_retry = match_qa_answer(f.get("label", "") or f.get("name", ""), f["kind"], probed_opts, qa_bank, profile)
                        if qa_retry and _apply_field_value(target_surface, f, qa_retry, "cv", file_registry, log_cb):
                            live_values[f["idx"]] = str(qa_retry)[:80]
                            total_filled += 1
                            continue
                refined_struct_need.append(f)

            # Pass B2: Map remaining structured controls (select/radio/checkbox/short text) with live form awareness & per-field reasoning
            SINGLE_FIELD_SCHEMA: dict[str, Any] = {
                "type": "object",
                "properties": {
                    "thought": {"type": "string"},
                    "skip": {"type": "boolean"},
                    "value": {"type": "string"},
                },
                "required": ["thought", "value"],
            }
            for i in range(0, len(refined_struct_need), 3):
                chunk = refined_struct_need[i : i + 3]
                chunk_desc = []
                for f in chunk:
                    row: dict[str, Any] = {"idx": f["idx"], "kind": f["kind"], "label": f["label"], "required": f["required"]}
                    if f.get("name"):
                        row["field_name"] = f["name"]
                    if f.get("options"):
                        row["options"] = f["options"][:25]
                    if f.get("placeholder"):
                        row["placeholder"] = f["placeholder"]
                    chunk_desc.append(row)

                form_ctx_chunk = _build_form_context_map(fields, live_values, focus_idx=chunk[0]["idx"] if chunk else None, max_chars=1200)
                prompt = (
                    f"PAGE: {form_info['title']} ({form_info['url']})\n"
                    f"CONTEXT: {form_info['headerText'][:600]}\n\n"
                    f"FORM FIELDS & LIVE VALUES SO FAR:\n{form_ctx_chunk}\n\n"
                    f"CANDIDATE:\n{profile_brief[:1100]}\n"
                    f"FACTS: {qa_bank.get('years_of_experience_num', 2)} yrs exp | {qa_bank.get('timezone', 'UTC')} timezone | Country: {qa_bank.get('country', '')}\n\n"
                    f"TARGET FIELDS TO FILL NOW:\n{json.dumps(chunk_desc, ensure_ascii=False)}\n\n"
                    "Rules:\n"
                    '- Return JSON: {"reasoning":"overall relationship check","company":"...","role_title":"...","fills":[{"idx":1,"thought":"why this value/skip fits given form & candidate","skip":false,"value":"...","file_role":"tailored_cv"}]}\n'
                    "- Reason FIRST inside each item's 'thought': check if this field depends on an earlier field (e.g. 'If other, please specify' when source was already selected -> set skip=true and value='').\n"
                    "- Include an entry in fills for EVERY idx listed.\n"
                    "- For radio/select/button_choice/custom_select: value MUST be ONE exact option from 'options' (or short matching country/label).\n"
                    "- Keep short text values under 120 chars; never copy prompt headers like 'FACTS:' or 'CANDIDATE:'. Never dump unrelated project essays.\n"
                    "- For checkbox_group: value is '|' separated exact options matching candidate skills.\n"
                    "- Never invent experience or change candidate timezone/YoE."
                )

                pass_ctx = 4096 if (form_thinking and model_supports_thinking(base_url, model)) else 3072
                mapped: dict[str, Any] = {}
                try:
                    mapped, _ = chat_json(
                        base_url=base_url,
                        model=model,
                        messages=[
                            {"role": "system", "content": "Reason carefully about how each target field relates to already-filled fields and candidate facts before returning JSON."},
                            {"role": "user", "content": prompt},
                        ],
                        api_key=api_key,
                        temperature=0.15,
                        json_schema=MAP_SCHEMA,
                        max_tokens=(1400 if form_thinking else 900),
                        num_ctx=pass_ctx,
                        think=bool(form_thinking),
                    )
                except Exception as exc:
                    log_cb("INFO", f"Chunk mapping fallback to 1-by-1 field mapping ({exc})")

                if mapped.get("reasoning"):
                    clean_reason = " ".join(str(mapped["reasoning"]).split())[:180]
                    log_cb("OBS", f"[THINK] Form chunk: {clean_reason}")

                if mapped.get("company") and not company_hint:
                    company_name = str(mapped["company"]).strip()
                if mapped.get("role_title") and not role_hint:
                    role_title = str(mapped["role_title"]).strip()

                by_idx = {f["idx"]: f for f in chunk}
                applied_idxs: set[int] = set()
                handled_idxs: set[int] = set()
                for item in mapped.get("fills") or []:
                    if not isinstance(item, dict):
                        continue
                    fmeta = by_idx.get(item.get("idx"))
                    if not fmeta or HONEYPOT_RE.match(fmeta.get("name", "")) or HONEYPOT_RE.match(fmeta.get("id", "")):
                        continue
                    if item.get("thought"):
                        clean_th = " ".join(str(item["thought"]).split())[:150]
                        log_cb("OBS", f"[THINK] '{fmeta.get('label','')[:32]}': {clean_th}")
                    if item.get("skip") and not fmeta.get("required"):
                        live_values[fmeta["idx"]] = "<skipped>"
                        handled_idxs.add(fmeta["idx"])
                        continue
                    raw_val = str(item.get("value") or "").strip()
                    if not raw_val:
                        continue

                    # Always humanize open-ended essay / cover-note answers (> 55 chars)
                    if fmeta["kind"] == "textarea" and len(raw_val) >= 55:
                        h = humanize_text(raw_val, kind="answer", llm=None, profile=profile, qa_bank=qa_bank, max_rewrites=0)
                        raw_val = h["text"]
                        humanize_score = min(humanize_score, int(h["score"]))
                        log_pending_qa(fmeta.get("label", ""), raw_val)

                    if _apply_field_value(
                        target_surface,
                        fmeta,
                        raw_val,
                        str(item.get("file_role") or "tailored_cv").strip().lower(),
                        file_registry,
                        log_cb,
                    ):
                        live_values[fmeta["idx"]] = raw_val[:80]
                        total_filled += 1
                        applied_idxs.add(fmeta["idx"])
                        handled_idxs.add(fmeta["idx"])

                # 1-by-1 single-field rescue when a small model drops/misses fields in a multi-field batch
                for fmeta in chunk:
                    if fmeta["idx"] in handled_idxs:
                        continue
                    if HONEYPOT_RE.match(fmeta.get("name", "")) or HONEYPOT_RE.match(fmeta.get("id", "")):
                        continue
                    opts_line = f"OPTIONS (pick ONE exact option): {json.dumps(fmeta.get('options')[:25], ensure_ascii=False)}\n" if fmeta.get("options") else ""
                    req_rule = "REQUIRED field: you MUST pick ONE exact option/answer and set skip=false." if fmeta.get("required") else "Set skip=true only if optional and unneeded."
                    single_prompt = (
                        f"ROLE: {role_title} at {company_name}\n"
                        f"FIELD: label={fmeta.get('label','')!r} kind={fmeta.get('kind')} required={bool(fmeta.get('required'))}\n"
                        f"{opts_line}"
                        f"FACTS: {qa_bank.get('years_of_experience_num', 2)} yrs exp | {qa_bank.get('timezone', 'UTC')} | Country: {qa_bank.get('country', '')}\n"
                        f"CANDIDATE: {profile_brief[:700]}\n\n"
                        'Return JSON: {"thought":"short reasoning","skip":false,"value":"exact option or concise answer"}. '
                        + req_rule
                    )
                    try:
                        s_res, _ = chat_json(
                            base_url=base_url,
                            model=model,
                            messages=[
                                {"role": "system", "content": "Answer this single form field accurately in JSON."},
                                {"role": "user", "content": single_prompt},
                            ],
                            api_key=api_key,
                            temperature=0.1,
                            json_schema=SINGLE_FIELD_SCHEMA,
                            max_tokens=(600 if form_thinking else 240),
                            num_ctx=pass_ctx,
                            think=bool(form_thinking),
                        )
                        if s_res.get("thought"):
                            clean_sth = " ".join(str(s_res["thought"]).split())[:150]
                            log_cb("OBS", f"[THINK] '{fmeta.get('label','')[:32]}': {clean_sth}")
                        if s_res.get("skip") and not fmeta.get("required"):
                            live_values[fmeta["idx"]] = "<skipped>"
                            handled_idxs.add(fmeta["idx"])
                            continue
                        s_val = str(s_res.get("value") or "").strip()
                        if s_val and _apply_field_value(target_surface, fmeta, s_val, "tailored_cv", file_registry, log_cb):
                            live_values[fmeta["idx"]] = s_val[:80]
                            total_filled += 1
                            applied_idxs.add(fmeta["idx"])
                            handled_idxs.add(fmeta["idx"])
                    except Exception:
                        pass

                # Fallback for missed role/position <select> dropdowns
                for fmeta in chunk:
                    if fmeta["idx"] in applied_idxs:
                        continue
                    if fmeta["kind"] == "select" and any(k in (fmeta.get("name", "") + fmeta.get("label", "")).lower() for k in ("role", "position", "job")):
                        opts = [o for o in (fmeta.get("options") or []) if not re.match(r"^(select|pick|choose)\b", o, re.I)]
                        best_opt = next((o for o in opts if any(k in o.lower() for k in ("engineer", "developer", "full-stack", "backend", "software"))), opts[0] if opts else "")
                        if best_opt and _apply_field_value(target_surface, fmeta, best_opt, "", file_registry, log_cb):
                            live_values[fmeta["idx"]] = best_opt[:80]
                            total_filled += 1

            # Wait briefly so any conditional DOM fields triggered by radio/select/checkbox can mount
            page.wait_for_timeout(650)

        # Wizard check: if there's an explicit Next/Continue button and NO Submit button yet, advance safely!
        submit_now = _find_submit_button(target_surface)
        next_now = _find_next_step_button(target_surface)
        if next_now and not submit_now:
            log_cb("STEP", f"Wizard step {step_num}: advancing via '{next_now.inner_text().strip()}'")
            try:
                next_now.click()
                page.wait_for_timeout(900)
                continue
            except Exception:
                break
        break

    # Post-fill audit: highlight any still-empty required fields & classify CAPTCHA/anti-bot gates
    missing_required: list[str] = []
    human_gates: list[str] = []
    try:
        target_surface, post_info = _resolve_form_surface(page)
        for f in post_info.get("fields") or []:
            if not f.get("required"):
                continue
            is_empty = (
                (f["kind"] in ("text", "textarea", "combobox", "custom_select", "select") and not str(f.get("value") or "").strip())
                or (f["kind"] in ("checkbox", "radio", "checkbox_group") and not f.get("checked"))
            )
            if is_empty:
                lbl = str(f.get("label") or f.get("name") or f"field_{f['idx']}").strip()[:50]
                missing_required.append(lbl)
                try:
                    loc = target_surface.locator(f'[data-ff-id="{f["idx"]}"]').first
                    if loc.count() > 0:
                        loc.evaluate("el => { el.style.outline = '2px solid #ef4444'; el.style.outlineOffset = '2px'; }")
                except Exception:
                    pass
        gate_blob = (page.content() or "")[:120000].lower()
        if "turnstile" in gate_blob or "challenges.cloudflare.com" in gate_blob:
            human_gates.append("Cloudflare Turnstile")
        if "hcaptcha" in gate_blob:
            human_gates.append("hCaptcha")
        if "recaptcha" in gate_blob or "g-recaptcha" in gate_blob:
            human_gates.append("reCAPTCHA")
        if "confirm you're a human" in gate_blob or "security code" in gate_blob:
            human_gates.append("Email Human-Verification Code")
        if post_info.get("hasImageCaptcha"):
            human_gates.append("Image CAPTCHA")
        if missing_required:
            log_cb("INFO", f"Required fields needing manual review: {missing_required}")
        if human_gates:
            log_cb("INFO", f"Human verification gate(s) detected (never bypassed): {human_gates}")
    except Exception:
        pass

    submit_btn = _find_submit_button(target_surface)
    if submit_btn:
        try:
            submit_btn.scroll_into_view_if_needed()
            submit_btn.evaluate("el => { el.style.outline = '3px solid #f59e0b'; el.style.outlineOffset = '3px'; }")
        except Exception:
            pass

    if auto_submit and submit_btn and not missing_required and not human_gates:
        log_cb("STEP", f"AUTO-SUBMIT active: clicking '{submit_btn.inner_text().strip()}' on {page.url}")
        submit_btn.click()
        page.wait_for_timeout(2500)
        return {
            "ok": True,
            "submitted": True,
            "filled_count": total_filled,
            "missing_required": missing_required,
            "human_gates": human_gates,
            "company": company_name,
            "role": role_title,
            "url": page.url,
            "tailored_cv_path": tailored_cv_path,
            "cover_letter_path": cover_letter_path,
            "ats_score_pct": ats_score_pct,
            "humanize_score": humanize_score,
        }

    if halt_mode == "keep_tab":
        log_cb("PAUSE", f"READY TO SUBMIT (tab left open): {role_title} @ {company_name} ({total_filled} fields filled) -> {page.url}")
        return {
            "ok": True,
            "submitted": False,
            "kept_tab": True,
            "stopped": False,
            "filled_count": total_filled,
            "missing_required": missing_required,
            "human_gates": human_gates,
            "company": company_name,
            "role": role_title,
            "url": page.url,
            "tailored_cv_path": tailored_cv_path,
            "cover_letter_path": cover_letter_path,
            "ats_score_pct": ats_score_pct,
            "humanize_score": humanize_score,
        }

    should_stop = pause_cb(
        "HALT_BEFORE_SUBMIT",
        f"Filled {total_filled} fields for {role_title} @ {company_name} ({page.url}). Review browser, complete any CAPTCHA, click Submit if ready, then Resume/Stop.",
    )
    return {
        "ok": True,
        "submitted": False,
        "kept_tab": False,
        "stopped": should_stop,
        "filled_count": total_filled,
        "missing_required": missing_required,
        "human_gates": human_gates,
        "company": company_name,
        "role": role_title,
        "url": page.url,
        "tailored_cv_path": tailored_cv_path,
        "cover_letter_path": cover_letter_path,
        "ats_score_pct": ats_score_pct,
        "humanize_score": humanize_score,
    }
