"""In-page JavaScript evaluated through CDP ``Runtime.evaluate``.

Faithfully aligned with Yukari-dsh-plugin ``host/browser/lib/page-scripts.js``:
computes read-only ``e<n>`` refs without mutating the DOM (no
``data-browser-ref`` attribute pollution), masks password/token/credential
fields inside the page before returning, uses native prototype value setters
and dispatches ``input`` / ``change`` events for controlled frameworks, and
handles ``contentEditable`` selection ranges.
"""

from __future__ import annotations

import json
from typing import Any

INTERACTIVE_SELECTOR = ",".join(
    (
        "a[href]",
        "area[href]",
        "button",
        'input:not([type="hidden"])',
        "select",
        "textarea",
        "summary",
        "label[for]",
        '[role="button"]',
        '[role="link"]',
        '[role="tab"]',
        '[role="checkbox"]',
        '[role="radio"]',
        '[role="switch"]',
        '[role="combobox"]',
        '[role="menuitem"]',
        '[role="option"]',
        '[role="searchbox"]',
        '[role="textbox"]',
        '[role="spinbutton"]',
        '[contenteditable=""]',
        '[contenteditable="true"]',
        "[onclick]",
    )
)

_PRELUDE = (
    f"const SELECTOR = {json.dumps(INTERACTIVE_SELECTOR)};\n"
    + r"""const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
const isVisible = (el) => {
  const rect = el.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return false;
  const style = getComputedStyle(el);
  return style.visibility !== 'hidden' && style.display !== 'none' && style.opacity !== '0';
};
const textOf = (el) => clean(el.innerText || el.textContent || '');
const SENSITIVE_FIELD = /(pass(?:word|wd|phrase)|secret|token|api[-_]?key|credential)/iu;
const sensitiveField = (el) => {
  const tag = el.tagName.toLowerCase();
  if (tag === 'input' && String(el.type || el.getAttribute('type') || '').toLowerCase() === 'password') return true;
  const autocomplete = clean(el.getAttribute('autocomplete')).toLowerCase();
  if (/^cc-|(^|\s)(current-password|new-password|one-time-code)($|\s)/u.test(autocomplete)) return true;
  return SENSITIVE_FIELD.test(clean([el.getAttribute('name'), el.getAttribute('id')].filter(Boolean).join(' ')));
};
const displayValue = (el, value, limit) => {
  if (!value) return undefined;
  return sensitiveField(el) ? '••••' : value.slice(0, limit);
};
const nameOf = (el) => {
  const tag = el.tagName.toLowerCase();
  const labelledBy = clean(el.getAttribute('aria-labelledby'))
    ? clean(el.getAttribute('aria-labelledby')).split(/\s+/).map((id) => {
        const target = document.getElementById(id);
        return target ? textOf(target) : '';
      }).join(' ')
    : '';
  const candidates = [
    clean(el.getAttribute('aria-label')),
    labelledBy,
    clean(el.getAttribute('placeholder')),
    clean(el.getAttribute('title')),
    clean(el.getAttribute('alt')),
    tag === 'input' && /^(button|submit|reset)$/i.test(el.type || '') ? clean(el.value) : '',
    textOf(el),
    tag === 'input' || tag === 'textarea' ? (sensitiveField(el) ? '' : clean(el.value)) : '',
    clean(el.getAttribute('name')),
  ];
  for (const candidate of candidates) {
    if (candidate) return candidate.slice(0, 140);
  }
  return '';
};
const collect = () => Array.from(document.querySelectorAll(SELECTOR));
const describe = (el, index) => {
  const tag = el.tagName.toLowerCase();
  const value = typeof el.value === 'string' ? el.value : '';
  const rect = el.getBoundingClientRect();
  return {
    ref: 'e' + index,
    tag,
    role: clean(el.getAttribute('role')) || undefined,
    type: clean(el.getAttribute('type')) || undefined,
    name: nameOf(el),
    value: displayValue(el, value, 120),
    href: clean(el.getAttribute('href')) || undefined,
    disabled: el.disabled === true || el.getAttribute('aria-disabled') === 'true',
    checked: el.checked === true || el.getAttribute('aria-checked') === 'true' || undefined,
    visible: isVisible(el),
    box: { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height) },
  };
};
const resolveTarget = (target) => {
  if (!target) return null;
  if (target.ref) {
    const list = collect();
    const index = Number.parseInt(String(target.ref).replace(/^e/i, ''), 10);
    if (!Number.isInteger(index) || index < 0 || index >= list.length) return null;
    return list[index];
  }
  if (target.selector) {
    try {
      return document.querySelector(target.selector);
    } catch {
      return null;
    }
  }
  if (target.text) {
    const list = collect();
    const needle = String(target.text).toLowerCase();
    const byText = list.find((el) => textOf(el).toLowerCase().includes(needle));
    if (byText) return byText;
    return list.find((el) => nameOf(el).toLowerCase().includes(needle)) || null;
  }
  return null;
};
const centerOf = (el) => {
  el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
  const rect = el.getBoundingClientRect();
  return {
    x: Math.round(rect.x + rect.width / 2),
    y: Math.round(rect.y + rect.height / 2),
    inside: rect.top >= 0 && rect.left >= 0 && rect.bottom <= (window.innerHeight || 0) && rect.right <= (window.innerWidth || 0),
  };
};
const describeTarget = (el) => ({ tag: el.tagName.toLowerCase(), name: nameOf(el), text: textOf(el).slice(0, 80) });
"""
)


def snapshot_expression(*, max_text: int = 12000, max_elements: int = 120) -> str:
    return (
        "(() => {\n"
        + _PRELUDE
        + f"const maxText = {json.dumps(max_text)};\n"
        + f"const maxElements = {json.dumps(max_elements)};\n"
        + """const all = collect();
const elements = all.map(describe).filter((entry) => entry.visible && (entry.name || entry.tag !== 'a')).slice(0, maxElements);
const text = document.body ? (document.body.innerText || document.body.textContent || '') : '';
const normalized = clean(text);
const selection = window.getSelection ? clean(String(window.getSelection())) : '';
return {
  url: location.href,
  title: document.title,
  readyState: document.readyState,
  text: normalized.slice(0, maxText),
  textTruncated: normalized.length > maxText,
  textLength: normalized.length,
  selection: selection.slice(0, 400) || undefined,
  scroll: { y: Math.round(window.scrollY || 0), height: Math.round(document.documentElement ? document.documentElement.scrollHeight : 0), viewport: Math.round(window.innerHeight || 0) },
  elements,
  elementCount: all.length,
  forms: Array.from(document.querySelectorAll('input,textarea,select')).length,
};
})()"""
    )


def resolve_expression(target: dict[str, Any]) -> str:
    """Return a short-lived handle with ``info`` and ``check()`` for pre-press verification."""
    return (
        "(() => {\n"
        + _PRELUDE
        + f"const target = {json.dumps(target)};\n"
        + """const el = resolveTarget(target);
if (!el) return null;
const center = centerOf(el);
const info = { ...describeTarget(el), ...center, disabled: el.disabled === true, value: displayValue(el, typeof el.value === 'string' ? el.value : '', 200) };
return {
  info,
  check() {
    if (!el.isConnected || el.ownerDocument !== document || resolveTarget(target) !== el ||
        !isVisible(el) || el.matches(':disabled') || el.closest('[inert],[aria-disabled="true"]')) return false;
    const hit = document.elementFromPoint(center.x, center.y);
    return hit === el || (hit !== null && el.contains(hit));
  }
};
})()"""
    )


def bounds_expression(target: dict[str, Any]) -> str:
    return (
        "(() => {\n"
        + _PRELUDE
        + f"const el = resolveTarget({json.dumps(target)});\n"
        + """if (!el) return { found: false };
const rect = el.getBoundingClientRect();
return { found: true, x: rect.x + (window.scrollX || 0), y: rect.y + (window.scrollY || 0), width: rect.width, height: rect.height };
})()"""
    )


def focus_expression(target: dict[str, Any]) -> str:
    return (
        "(() => {\n"
        + _PRELUDE
        + f"const el = resolveTarget({json.dumps(target)});\n"
        + """if (!el) return { found: false };
el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
if (typeof el.focus === 'function') el.focus();
const editable = el.isContentEditable === true || /^(input|textarea)$/i.test(el.tagName);
if (el.isContentEditable) {
  const range = document.createRange();
  range.selectNodeContents(el);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
} else if (editable) {
  const setter = Object.getOwnPropertyDescriptor(el.constructor.prototype, 'value');
  if (setter && setter.set) setter.set.call(el, ''); else el.value = '';
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
}
return { found: true, ...describeTarget(el), editable: !!editable || el.isContentEditable === true, readOnly: el.readOnly === true || el.disabled === true };
})()"""
    )


def value_expression(target: dict[str, Any]) -> str:
    return (
        "(() => {\n"
        + _PRELUDE
        + f"const el = resolveTarget({json.dumps(target)});\n"
        + """if (!el) return { found: false };
const raw = typeof el.value === 'string' ? el.value : textOf(el).slice(0, 400);
return {
  found: true,
  value: sensitiveField(el) ? (raw ? '••••' : undefined) : raw,
  checked: el.checked === true || undefined,
};
})()"""
    )


def scroll_expression() -> str:
    return (
        "(() => {\n"
        + _PRELUDE
        + "return { y: Math.round(window.scrollY || 0), height: Math.round(document.documentElement ? document.documentElement.scrollHeight : 0), viewport: Math.round(window.innerHeight || 0) };\n"
        + "})()"
    )


__all__ = [
    "INTERACTIVE_SELECTOR",
    "bounds_expression",
    "focus_expression",
    "resolve_expression",
    "scroll_expression",
    "snapshot_expression",
    "value_expression",
]
