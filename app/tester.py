"""Deterministic QA Testing Engine: links, images, buttons, forms, visibility, layout & evidence."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlparse

import httpx
from playwright.async_api import Browser, BrowserContext, Page

from app.config import (
    ACTION_TIMEOUT_MS,
    DANGEROUS_ACTION_WORDS,
    LINK_HTTP_TIMEOUT_S,
    PAGE_TIMEOUT_MS,
    VIEWPORTS,
)
from app.crawler import page_slug, scroll_for_lazy_content
from app.models import (
    CheckResult,
    IssueItem,
    PageInventory,
)

TesterProgressCallback = Callable[[str, str, int, str], Awaitable[None]]


def _short_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


def _is_dangerous_button(text: str) -> bool:
    low = text.strip().lower()
    return any(word in low for word in DANGEROUS_ACTION_WORDS)


async def capture_evidence_screenshot(
    page: Page,
    selectors: list[str],
    out_path: Path,
    run_dir: Path,
    viewport: tuple[int, int] | None = None,
) -> str:
    """Outline offending element(s) in red, capture screenshot, and restore DOM styles."""
    if viewport:
        await page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
        await asyncio.sleep(0.18)

    valid_selectors = [s for s in selectors if s]
    try:
        if valid_selectors:
            await page.evaluate(
                """(sels) => {
                  window.__ssHighlights = [];
                  for (const sel of sels) {
                    try {
                      const el = document.querySelector(sel);
                      if (!el) continue;
                      window.__ssHighlights.push({
                        el,
                        outline: el.style.outline,
                        outlineOffset: el.style.outlineOffset,
                        boxShadow: el.style.boxShadow,
                      });
                      el.style.outline = '4px solid #ef4444';
                      el.style.outlineOffset = '2px';
                      el.style.boxShadow = '0 0 0 6px rgba(239, 68, 68, 0.25)';
                    } catch (e) {}
                  }
                  const first = window.__ssHighlights[0]?.el;
                  if (first && first.scrollIntoView) {
                    first.scrollIntoView({ behavior: 'instant', block: 'center', inline: 'center' });
                  }
                }""",
                valid_selectors,
            )
            await asyncio.sleep(0.12)

        await page.screenshot(path=str(out_path), full_page=not bool(valid_selectors))
    finally:
        try:
            await page.evaluate(
                """() => {
                  for (const item of (window.__ssHighlights || [])) {
                    item.el.style.outline = item.outline || '';
                    item.el.style.outlineOffset = item.outlineOffset || '';
                    item.el.style.boxShadow = item.boxShadow || '';
                  }
                  window.__ssHighlights = [];
                }"""
            )
        except Exception:
            pass

    return out_path.relative_to(run_dir).as_posix()


async def _check_link_http(
    client: httpx.AsyncClient,
    url: str,
    cache: dict[str, tuple[int | None, str]],
) -> tuple[int | None, str]:
    """Check HTTP status using HEAD with GET fallback. Caches by URL."""
    if url in cache:
        return cache[url]
    try:
        resp = await client.head(url)
        if resp.status_code in {400, 405, 501}:
            async with client.stream("GET", url) as get_resp:
                result = (get_resp.status_code, "")
        else:
            result = (resp.status_code, "")
    except Exception:
        try:
            async with client.stream("GET", url) as get_resp:
                result = (get_resp.status_code, "")
        except Exception as exc:
            result = (None, str(exc)[:180])
    cache[url] = result
    return result


_LAYOUT_CHECK_JS = r"""
() => {
  const vw = document.documentElement.clientWidth || window.innerWidth;
  const vh = document.documentElement.clientHeight || window.innerHeight;
  const scrollW = document.documentElement.scrollWidth;

  function cssPath(el) {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) return '#' + CSS.escape(el.id);
    const parts = [];
    let curr = el;
    while (curr && curr.nodeType === 1 && curr !== document.body && curr !== document.documentElement) {
      let sel = curr.tagName.toLowerCase();
      if (curr.id) {
        parts.unshift('#' + CSS.escape(curr.id));
        break;
      }
      const parent = curr.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter(c => c.tagName === curr.tagName);
        if (siblings.length > 1) sel += `:nth-of-type(${siblings.indexOf(curr) + 1})`;
      }
      parts.unshift(sel);
      curr = parent;
    }
    return parts.join(' > ') || el.tagName.toLowerCase();
  }

  function isVisible(el) {
    if (!el) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') <= 0.05) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 1 && r.height > 1;
  }

  // 1. Horizontal overflow & off-screen elements
  const horizontalOverflow = scrollW > vw + 2;
  const offscreen = [];
  const allVis = Array.from(document.querySelectorAll('body *')).filter(el => {
    if (!isVisible(el)) return false;
    const tag = el.tagName.toLowerCase();
    if (['script', 'style', 'noscript', 'svg', 'path', 'br', 'hr'].includes(tag)) return false;
    return true;
  });

  for (const el of allVis) {
    const r = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    if (style.overflowX === 'auto' || style.overflowX === 'scroll') continue;
    if (r.right > vw + 4 || r.left < -4) {
      // Prefer leaf-ish or block elements rather than body/html wrappers
      if (el.tagName.toLowerCase() !== 'main' && el.tagName.toLowerCase() !== 'section') {
        offscreen.push({
          selector: cssPath(el),
          right: Math.round(r.right),
          left: Math.round(r.left),
          vw,
          text: (el.innerText || '').trim().slice(0, 60),
        });
      }
    }
  }

  // 2. Overlapping elements (ignore parent/child and intentional header/sticky/modal layers)
  const candidates = Array.from(document.querySelectorAll(
    'h1, h2, h3, h4, p, a, button, img, input, textarea, select, [class*="badge"], [class*="ribbon"], [class*="card"], [class*="alert"]'
  )).filter(el => {
    if (!isVisible(el)) return false;
    if (el.closest('header, nav')) return false;
    const s = window.getComputedStyle(el);
    if (s.position === 'fixed') return false;
    return true;
  }).slice(0, 120);

  const overlaps = [];
  for (let i = 0; i < candidates.length; i++) {
    const a = candidates[i];
    const ra = a.getBoundingClientRect();
    for (let j = i + 1; j < candidates.length; j++) {
      const b = candidates[j];
      if (a.contains(b) || b.contains(a)) continue;
      const rb = b.getBoundingClientRect();
      const ox = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
      const oy = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
      if (ox >= 12 && oy >= 12) {
        overlaps.push({
          selectorA: cssPath(a),
          selectorB: cssPath(b),
          overlapPx: `${Math.round(ox)}x${Math.round(oy)}px`,
          desc: `${a.tagName.toLowerCase()} overlaps ${b.tagName.toLowerCase()}`,
        });
        if (overlaps.length >= 6) break;
      }
    }
    if (overlaps.length >= 6) break;
  }

  // 3. Clipped text
  const clipped = [];
  for (const el of Array.from(document.querySelectorAll('h1, h2, h3, p, a, button, span, div')).slice(0, 200)) {
    if (!isVisible(el)) continue;
    const s = window.getComputedStyle(el);
    const clipsX = (s.overflowX === 'hidden' || s.overflowX === 'clip') && el.scrollWidth > el.clientWidth + 6;
    const clipsY = (s.overflowY === 'hidden' || s.overflowY === 'clip') && el.scrollHeight > el.clientHeight + 8;
    if ((clipsX || clipsY) && el.clientWidth > 10 && el.clientHeight > 10 && (el.innerText || '').trim().length > 0) {
      // Ignore visually hidden sr-only helpers or icon wrappers
      if (el.clientWidth <= 2 || el.clientHeight <= 2) continue;
      if (el.children.length > 2) continue;
      clipped.push({
        selector: cssPath(el),
        text: (el.innerText || '').trim().slice(0, 60),
        scrollWidth: el.scrollWidth,
        clientWidth: el.clientWidth,
        scrollHeight: el.scrollHeight,
        clientHeight: el.clientHeight,
      });
      if (clipped.length >= 5) break;
    }
  }

  // 4. Small tap targets (buttons, nav links, form inputs; exclude inline paragraph prose links)
  const smallTargets = [];
  if (vw <= 800) {
    const tapEls = Array.from(document.querySelectorAll('button, input:not([type="hidden"]), select, textarea, nav a, .btn'));
    for (const el of tapEls) {
      if (!isVisible(el)) continue;
      const r = el.getBoundingClientRect();
      if (r.width < 32 || r.height < 32) {
        smallTargets.push({
          selector: cssPath(el),
          size: `${Math.round(r.width)}x${Math.round(r.height)}px`,
          text: (el.innerText || el.getAttribute('aria-label') || el.name || '').trim().slice(0, 50),
        });
        if (smallTargets.length >= 6) break;
      }
    }
  }

  // 5. Key element visibility (h1, nav, primary CTA, forms)
  const h1Els = Array.from(document.querySelectorAll('h1'));
  const h1Visible = h1Els.some(isVisible);
  const navEls = Array.from(document.querySelectorAll('nav, [role="navigation"]')).filter(n => n.querySelectorAll('a, button').length > 0);
  const navPresent = navEls.length > 0;
  const navVisible = navEls.some(isVisible);
  const ctaEls = Array.from(document.querySelectorAll('main a.btn-primary, main button.btn-primary, main a.btn, main button, a[href*="contact"], button[type="submit"]'));
  const ctaPresent = ctaEls.length > 0;
  const ctaVisible = ctaEls.some(isVisible);
  const formEls = Array.from(document.querySelectorAll('form'));
  const formPresent = formEls.length > 0;
  const formVisible = formEls.some(isVisible);

  return {
    vw,
    scrollW,
    horizontalOverflow,
    offscreen: offscreen.slice(0, 5),
    overlaps,
    clipped,
    smallTargets,
    visibility: {
      h1Count: h1Els.length,
      h1Visible,
      navPresent,
      navVisible,
      ctaPresent,
      ctaVisible,
      formPresent,
      formVisible,
    },
  };
}
"""


async def _run_button_checks(
    context: BrowserContext,
    inv: PageInventory,
    run_dir: Path,
    evidence_dir: Path,
    checks: list[CheckResult],
) -> None:
    """Click safe non-submit buttons from fresh page states and check for observable reaction."""
    slug = page_slug(inv.url)
    for idx, btn in enumerate(inv.buttons):
        if btn.is_submit:
            continue
        label = btn.text or btn.selector
        cid = f"btn_{slug}_{idx}"
        if btn.disabled:
            checks.append(
                CheckResult(
                    check_id=cid,
                    check_type="button",
                    status="skipped",
                    page_url=inv.url,
                    screen_size="1440x900",
                    selector=btn.selector,
                    region="Interactive controls",
                    title=f"Button '{label}' is disabled",
                    observed_value="disabled=true",
                    expected_value="Enabled button",
                    dedupe_key=f"btn_disabled:{btn.selector}",
                )
            )
            continue

        if _is_dangerous_button(label):
            checks.append(
                CheckResult(
                    check_id=cid,
                    check_type="button",
                    status="skipped",
                    page_url=inv.url,
                    screen_size="1440x900",
                    selector=btn.selector,
                    region="Interactive controls",
                    title=f"Skipped sensitive button '{label}'",
                    observed_value="Matched safety exclusion list",
                    expected_value="Not clicked for safety",
                    dedupe_key=f"btn_safe_skip:{label}",
                )
            )
            continue

        page = await context.new_page()
        page.set_default_timeout(ACTION_TIMEOUT_MS)
        requests_fired: list[str] = []
        dialogs_seen: list[str] = []
        try:
            await page.goto(inv.url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            try:
                await page.wait_for_load_state("networkidle", timeout=3_000)
            except Exception:
                pass

            loc = page.locator(btn.selector).first
            if await loc.count() == 0 or not await loc.is_visible():
                checks.append(
                    CheckResult(
                        check_id=cid,
                        check_type="button",
                        status="skipped",
                        page_url=inv.url,
                        screen_size="1440x900",
                        selector=btn.selector,
                        region="Interactive controls",
                        title=f"Button '{label}' not visible in default desktop state",
                        observed_value="Hidden or collapsed",
                        dedupe_key=f"btn_hidden:{btn.selector}",
                    )
                )
                continue

            before_url = page.url
            before_snap = await page.evaluate(
                """(sel) => {
                  const el = document.querySelector(sel);
                  const attrs = el ? Array.from(el.attributes).map(a => a.name + '=' + a.value).join(';') : '';
                  return {
                    htmlLen: document.body.innerHTML.length,
                    text: document.body.innerText,
                    attrs,
                    scrollY: window.scrollY,
                  };
                }""",
                btn.selector,
            )

            page.on("request", lambda req: requests_fired.append(req.url))

            async def handle_dialog(d):
                dialogs_seen.append(d.message)
                await d.dismiss()

            page.on("dialog", lambda d: asyncio.create_task(handle_dialog(d)))

            await loc.click()
            await asyncio.sleep(0.45)

            after_url = page.url
            after_snap = await page.evaluate(
                """(sel) => {
                  const el = document.querySelector(sel);
                  const attrs = el ? Array.from(el.attributes).map(a => a.name + '=' + a.value).join(';') : '';
                  return {
                    htmlLen: document.body.innerHTML.length,
                    text: document.body.innerText,
                    attrs,
                    scrollY: window.scrollY,
                  };
                }""",
                btn.selector,
            )

            reacted = (
                after_url != before_url
                or len(requests_fired) > 0
                or len(dialogs_seen) > 0
                or after_snap["htmlLen"] != before_snap["htmlLen"]
                or after_snap["text"] != before_snap["text"]
                or after_snap["attrs"] != before_snap["attrs"]
                or abs(after_snap["scrollY"] - before_snap["scrollY"]) > 5
            )

            if reacted:
                checks.append(
                    CheckResult(
                        check_id=cid,
                        check_type="button",
                        status="pass",
                        page_url=inv.url,
                        screen_size="1440x900",
                        selector=btn.selector,
                        region="Interactive controls",
                        title=f"Button '{label}' produces an observable reaction",
                        observed_value="DOM/URL/network/dialog reaction detected",
                        expected_value="Observable UI or navigation reaction",
                    )
                )
            else:
                ev_path = evidence_dir / f"{cid}.png"
                rel_ev = await capture_evidence_screenshot(page, [btn.selector], ev_path, run_dir)
                checks.append(
                    CheckResult(
                        check_id=cid,
                        check_type="button",
                        status="fail",
                        page_url=inv.url,
                        screen_size="1440x900",
                        selector=btn.selector,
                        region="Interactive controls",
                        title=f"Dead or unresponsive button: '{label}'",
                        observed_value="Clicked button produced no URL, DOM, network, dialog, or scroll change",
                        expected_value="Visible feedback, navigation, or network request on click",
                        rule_severity="High",
                        rule_category="Functional",
                        rule_explanation=f"Clicking button '{label}' ({btn.selector}) triggered no state change or handler.",
                        rule_impact="Users attempting this action receive zero response and may abandon the flow.",
                        rule_fix="Attach an active event listener, link target, or remove the non-functional control.",
                        evidence_screenshot=rel_ev,
                        dedupe_key=f"dead_button:{label.lower()}:{btn.selector}",
                    )
                )
        except Exception as exc:
            checks.append(
                CheckResult(
                    check_id=cid,
                    check_type="button",
                    status="skipped",
                    page_url=inv.url,
                    screen_size="1440x900",
                    selector=btn.selector,
                    region="Interactive controls",
                    title=f"Button '{label}' check skipped due to error",
                    observed_value=str(exc)[:180],
                )
            )
        finally:
            await page.close()


async def _run_form_checks(
    context: BrowserContext,
    inv: PageInventory,
    allow_form_submission: bool,
    run_dir: Path,
    evidence_dir: Path,
    checks: list[CheckResult],
) -> None:
    """Test required validation, invalid email rejection, and dummy-data form submission."""
    slug = page_slug(inv.url)
    for idx, form in enumerate(inv.forms):
        prefix = f"form_{slug}_{idx}"
        has_required = any(f.required for f in form.fields)
        email_fields = [
            f for f in form.fields if f.field_type == "email" or "email" in (f.name + f.label).lower()
        ]

        # 1. Required-field validation
        if has_required and form.submit_selector:
            page = await context.new_page()
            page.set_default_timeout(ACTION_TIMEOUT_MS)
            try:
                await page.goto(inv.url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                submit_loc = page.locator(form.submit_selector).first
                if await submit_loc.count() > 0 and await submit_loc.is_visible():
                    before_url = page.url
                    reqs: list[str] = []
                    page.on("request", lambda r: reqs.append(r.url))
                    await submit_loc.click()
                    await asyncio.sleep(0.35)
                    invalid_count = await page.evaluate(
                        """(sel) => {
                          const f = document.querySelector(sel);
                          return f ? f.querySelectorAll(':invalid').length : 0;
                        }""",
                        form.selector,
                    )
                    blocked = invalid_count > 0 or (page.url == before_url and len(reqs) == 0)
                    checks.append(
                        CheckResult(
                            check_id=f"{prefix}_req",
                            check_type="form",
                            status="pass" if blocked else "fail",
                            page_url=inv.url,
                            screen_size="1440x900",
                            selector=form.selector,
                            region="Form validation",
                            title="Required-field validation prevents empty submission" if blocked else "Form allows empty required submission",
                            observed_value=f"invalid_fields={invalid_count}, requests={len(reqs)}",
                            expected_value="Submission blocked when required fields are empty",
                            rule_severity="Medium",
                            rule_category="Functional",
                            rule_explanation="Submitting empty required fields was not blocked by client-side validation.",
                            rule_impact="Users can submit incomplete data without clear guidance.",
                            rule_fix="Add required attributes and inline validation messages before submitting.",
                            dedupe_key=f"form_req:{form.selector}",
                        )
                    )
            finally:
                await page.close()
        else:
            checks.append(
                CheckResult(
                    check_id=f"{prefix}_req",
                    check_type="form",
                    status="skipped",
                    page_url=inv.url,
                    screen_size="1440x900",
                    selector=form.selector,
                    region="Form validation",
                    title="Required-field validation check skipped (no required fields or submit button)",
                    observed_value="No required fields detected",
                )
            )

        # 2. Invalid email validation
        if email_fields and form.submit_selector:
            page = await context.new_page()
            page.set_default_timeout(ACTION_TIMEOUT_MS)
            try:
                await page.goto(inv.url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                for fld in form.fields:
                    if fld.field_type in {"hidden", "submit", "button", "reset"}:
                        continue
                    loc = page.locator(fld.selector).first
                    if await loc.count() == 0 or not await loc.is_visible():
                        continue
                    if fld in email_fields:
                        await loc.fill("not-an-email")
                    elif fld.tag == "textarea" or fld.field_type in {"text", "search", "tel", "url"}:
                        await loc.fill("QA Validation Test")
                reqs_invalid: list[str] = []
                page.on("request", lambda r: reqs_invalid.append(r.url))
                await page.locator(form.submit_selector).first.click()
                await asyncio.sleep(0.35)
                invalid_email = await page.evaluate(
                    """(sel) => {
                      const f = document.querySelector(sel);
                      return f ? f.querySelectorAll('input[type="email"]:invalid, :invalid').length : 0;
                    }""",
                    form.selector,
                )
                caught = invalid_email > 0 or len(reqs_invalid) == 0
                checks.append(
                    CheckResult(
                        check_id=f"{prefix}_email",
                        check_type="form",
                        status="pass" if caught else "fail",
                        page_url=inv.url,
                        screen_size="1440x900",
                        selector=email_fields[0].selector,
                        region="Form validation",
                        title="Invalid email format is rejected" if caught else "Invalid email format accepted",
                        observed_value=f"invalid_count={invalid_email}, requests={len(reqs_invalid)}",
                        expected_value="Invalid email rejected before submit",
                        rule_severity="Medium",
                        rule_category="Functional",
                        rule_explanation="The form accepted a malformed email address ('not-an-email').",
                        rule_impact="Invalid contact addresses may be submitted and fail silently.",
                        rule_fix="Use type='email' and explicit email format validation.",
                        dedupe_key=f"form_email:{form.selector}",
                    )
                )
            finally:
                await page.close()

        # 3. Valid dummy data submission
        cid_sub = f"{prefix}_submit"
        if not allow_form_submission:
            checks.append(
                CheckResult(
                    check_id=cid_sub,
                    check_type="form",
                    status="skipped",
                    page_url=inv.url,
                    screen_size="1440x900",
                    selector=form.selector,
                    region="Form submission",
                    title="Form submission skipped (disabled for external site safety)",
                    observed_value="allow_form_submission=false",
                    expected_value="Only submit forms when explicitly allowed",
                )
            )
            continue

        if not form.submit_selector:
            checks.append(
                CheckResult(
                    check_id=cid_sub,
                    check_type="form",
                    status="skipped",
                    page_url=inv.url,
                    screen_size="1440x900",
                    selector=form.selector,
                    region="Form submission",
                    title="Form submission skipped (no submit button found)",
                    observed_value="Missing submit selector",
                )
            )
            continue

        page = await context.new_page()
        page.set_default_timeout(ACTION_TIMEOUT_MS)
        form_responses: list[tuple[str, int]] = []
        try:
            await page.goto(inv.url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
            for fld in form.fields:
                if fld.field_type in {"hidden", "submit", "button", "reset", "file"}:
                    continue
                loc = page.locator(fld.selector).first
                if await loc.count() == 0 or not await loc.is_visible():
                    continue
                if fld.field_type == "email" or "email" in (fld.name + fld.label).lower():
                    await loc.fill("qa.tester@example.com")
                elif fld.field_type == "checkbox":
                    await loc.check()
                elif fld.tag == "select":
                    opts = await loc.locator("option").all_inner_texts()
                    if len(opts) > 1:
                        await loc.select_option(index=1)
                elif fld.tag == "textarea":
                    await loc.fill("Automated QA verification test inquiry from SiteSentinel.")
                elif fld.field_type == "tel":
                    await loc.fill("5550101234")
                elif fld.field_type == "password":
                    await loc.fill("TestPass!234")
                else:
                    await loc.fill("Alex Tester")

            def on_form_resp(resp):
                if resp.request.method in {"POST", "PUT", "PATCH"} or resp.request.resource_type in {"fetch", "xhr", "document"}:
                    form_responses.append((resp.url, resp.status))

            page.on("response", on_form_resp)
            before_url = page.url
            before_text = await page.evaluate("() => document.body.innerText")
            await page.locator(form.submit_selector).first.click()
            await asyncio.sleep(0.9)

            after_url = page.url
            after_text = await page.evaluate("() => document.body.innerText")
            error_statuses = [(u, s) for u, s in form_responses if s >= 400]
            has_error_ui = await page.evaluate(
                """(sel) => {
                  const err = document.querySelector('.alert-error, [role="alert"].error, .error-message');
                  return err && err.offsetParent !== null ? err.innerText.trim() : '';
                }""",
                form.selector,
            )

            if error_statuses or has_error_ui:
                status_str = ", ".join(f"HTTP {s} ({u})" for u, s in error_statuses) or has_error_ui
                ev_path = evidence_dir / f"{cid_sub}.png"
                rel_ev = await capture_evidence_screenshot(page, [form.selector], ev_path, run_dir)
                sev = "Critical" if any(s >= 500 for _, s in error_statuses) else "High"
                checks.append(
                    CheckResult(
                        check_id=cid_sub,
                        check_type="form",
                        status="fail",
                        page_url=inv.url,
                        screen_size="1440x900",
                        selector=form.selector,
                        region="Form submission",
                        title=f"Form submission failed with server/error response",
                        observed_value=f"{status_str}; UI feedback: {has_error_ui[:160]}".strip("; "),
                        expected_value="HTTP 2xx/3xx response with confirmation feedback",
                        rule_severity=sev,
                        rule_category="Functional",
                        rule_explanation=f"Submitting valid dummy data triggered {status_str}.",
                        rule_impact="Visitors cannot complete the core form/lead submission workflow.",
                        rule_fix="Inspect backend endpoint logs/SMTP configuration and return a 200/201 response.",
                        evidence_screenshot=rel_ev,
                        dedupe_key=f"form_submit_err:{form.selector}:{status_str}",
                    )
                )
            elif after_url != before_url or after_text != before_text or form_responses:
                checks.append(
                    CheckResult(
                        check_id=cid_sub,
                        check_type="form",
                        status="pass",
                        page_url=inv.url,
                        screen_size="1440x900",
                        selector=form.selector,
                        region="Form submission",
                        title="Form submits valid data with success response",
                        observed_value="Form submitted without HTTP >= 400 error",
                        expected_value="Successful submission response and feedback",
                    )
                )
            else:
                ev_path = evidence_dir / f"{cid_sub}.png"
                rel_ev = await capture_evidence_screenshot(page, [form.selector], ev_path, run_dir)
                checks.append(
                    CheckResult(
                        check_id=cid_sub,
                        check_type="form",
                        status="fail",
                        page_url=inv.url,
                        screen_size="1440x900",
                        selector=form.selector,
                        region="Form submission",
                        title="Form submission produced no visible feedback or network request",
                        observed_value="No URL change, DOM feedback, or HTTP response after valid submit",
                        expected_value="Visible confirmation or navigation",
                        rule_severity="High",
                        rule_category="Functional",
                        rule_explanation="Valid form submission did not trigger a visible confirmation or request.",
                        rule_impact="Users cannot tell whether their submission succeeded.",
                        rule_fix="Handle form submit event and render clear confirmation feedback.",
                        evidence_screenshot=rel_ev,
                        dedupe_key=f"form_no_feedback:{form.selector}",
                    )
                )
        except Exception as exc:
            checks.append(
                CheckResult(
                    check_id=cid_sub,
                    check_type="form",
                    status="skipped",
                    page_url=inv.url,
                    screen_size="1440x900",
                    selector=form.selector,
                    region="Form submission",
                    title="Form submission check skipped due to runtime error",
                    observed_value=str(exc)[:180],
                )
            )
        finally:
            await page.close()


async def run_testing_engine(
    browser: Browser,
    pages: list[PageInventory],
    run_dir: Path,
    allow_form_submission: bool,
    on_progress: TesterProgressCallback | None = None,
) -> list[CheckResult]:
    """Execute Stage 2 functional, accessibility, visibility, and responsive checks."""
    evidence_dir = run_dir / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    checks: list[CheckResult] = []
    link_cache: dict[str, tuple[int | None, str]] = {}

    context = await browser.new_context(viewport={"width": VIEWPORTS[0][1], "height": VIEWPORTS[0][2]})
    http_client = httpx.AsyncClient(
        follow_redirects=True,
        timeout=LINK_HTTP_TIMEOUT_S,
        headers={"User-Agent": "SiteSentinelQA/1.0"},
    )

    try:
        for inv in pages:
            slug = page_slug(inv.url)
            if inv.load_error or (inv.status_code is not None and inv.status_code >= 400):
                checks.append(
                    CheckResult(
                        check_id=f"nav_{slug}",
                        check_type="navigation",
                        status="fail",
                        page_url=inv.url,
                        screen_size="1440x900",
                        region="Page Load",
                        title=f"Page failed to load cleanly ({inv.status_code or 'error'})",
                        observed_value=inv.load_error or f"HTTP {inv.status_code}",
                        expected_value="HTTP 200 OK without load timeout",
                        rule_severity="Critical",
                        rule_category="Functional",
                        rule_explanation=f"Navigating to {inv.url} failed or returned HTTP {inv.status_code}.",
                        rule_impact="Visitors cannot access this page at all.",
                        rule_fix="Fix server route or broken internal URL.",
                        evidence_screenshot=inv.screenshots.get("1440x900", ""),
                        dedupe_key=f"page_load:{inv.url}",
                    )
                )
                continue

            page = await context.new_page()
            page.set_default_timeout(ACTION_TIMEOUT_MS)
            try:
                await page.goto(inv.url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                try:
                    await page.wait_for_load_state("networkidle", timeout=3_000)
                except Exception:
                    pass
                await scroll_for_lazy_content(page)

                if on_progress:
                    await on_progress("Testing links, images & layout", inv.url, len(checks), "")

                # 1. Links check
                seen_page_links: set[str] = set()
                for idx, link in enumerate(inv.links):
                    key = f"{link.href}|{link.resolved_url}"
                    if key in seen_page_links:
                        continue
                    seen_page_links.add(key)
                    cid = f"link_{slug}_{idx}"
                    href_raw = link.href.strip()

                    if not href_raw or href_raw in {"#", "#!"}:
                        ev_path = evidence_dir / f"{cid}.png"
                        rel_ev = await capture_evidence_screenshot(page, [link.selector], ev_path, run_dir)
                        checks.append(
                            CheckResult(
                                check_id=cid,
                                check_type="link",
                                status="fail",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=link.selector,
                                region="Navigation / Links",
                                title=f"Empty or placeholder '#' link: '{link.text or href_raw}'",
                                observed_value=f"href='{href_raw}'",
                                expected_value="Valid navigable destination URL",
                                rule_severity="Medium",
                                rule_category="Functional",
                                rule_explanation=f"Link '{link.text or link.selector}' points to '{href_raw or '(empty)'}'.",
                                rule_impact="Clicking this link leads nowhere and confuses users.",
                                rule_fix="Replace placeholder href with a valid URL or use a <button> if triggering JS.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"empty_link:{link.text.lower()}:{href_raw}",
                            )
                        )
                        continue

                    if href_raw.lower().startswith(("mailto:", "tel:")):
                        checks.append(
                            CheckResult(
                                check_id=cid,
                                check_type="link",
                                status="skipped",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=link.selector,
                                region="Navigation / Links",
                                title=f"Protocol link skipped ({href_raw.split(':', 1)[0]})",
                                observed_value=href_raw,
                            )
                        )
                        continue

                    if href_raw.startswith("#") and len(href_raw) > 1:
                        target_id = href_raw[1:]
                        anchor_exists = await page.evaluate(
                            "(tid) => Boolean(document.getElementById(tid) || document.querySelector(`[name='${CSS.escape(tid)}']`))",
                            target_id,
                        )
                        checks.append(
                            CheckResult(
                                check_id=cid,
                                check_type="link",
                                status="pass" if anchor_exists else "fail",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=link.selector,
                                region="Navigation / Links",
                                title=(
                                    f"In-page anchor '{href_raw}' target exists"
                                    if anchor_exists
                                    else f"Broken in-page anchor '{href_raw}'"
                                ),
                                observed_value=f"target_exists={anchor_exists}",
                                expected_value="Matching element id or name on page",
                                rule_severity="Low",
                                rule_category="Functional",
                                rule_explanation=f"Anchor link '{href_raw}' has no matching target element on the page.",
                                rule_impact="Clicking this anchor scrolls nowhere.",
                                rule_fix="Ensure the target section id matches the anchor href.",
                                dedupe_key=f"broken_anchor:{inv.url}:{href_raw}",
                            )
                        )
                        continue

                    if not link.resolved_url:
                        ev_path = evidence_dir / f"{cid}.png"
                        rel_ev = await capture_evidence_screenshot(page, [link.selector], ev_path, run_dir)
                        checks.append(
                            CheckResult(
                                check_id=cid,
                                check_type="link",
                                status="fail",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=link.selector,
                                region="Navigation / Links",
                                title=f"Unresolvable link href: '{href_raw}'",
                                observed_value=href_raw,
                                expected_value="Valid HTTP(S) URL",
                                rule_severity="Medium",
                                rule_category="Functional",
                                rule_explanation=f"Link href '{href_raw}' cannot be resolved to a valid HTTP URL.",
                                rule_impact="Users cannot navigate using this link.",
                                rule_fix="Use a valid HTTP(S) route instead of inline/invalid href.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"bad_href:{href_raw}",
                            )
                        )
                        continue

                    status_code, err_text = await _check_link_http(http_client, link.resolved_url, link_cache)
                    if status_code in {401, 403, 429}:
                        checks.append(
                            CheckResult(
                                check_id=cid,
                                check_type="link",
                                status="skipped",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=link.selector,
                                region="Navigation / Links",
                                title=f"Link unverified (HTTP {status_code}): {link.resolved_url}",
                                observed_value=f"HTTP {status_code} (auth/rate-limit protected)",
                                expected_value="Unverified external/protected link",
                            )
                        )
                    elif status_code is None or status_code >= 400:
                        ev_path = evidence_dir / f"{cid}.png"
                        rel_ev = await capture_evidence_screenshot(page, [link.selector], ev_path, run_dir)
                        obs = f"HTTP {status_code}" if status_code else f"Network error: {err_text}"
                        checks.append(
                            CheckResult(
                                check_id=cid,
                                check_type="link",
                                status="fail",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=link.selector,
                                region="Navigation / Links",
                                title=f"Broken link ({obs}): {link.text or link.resolved_url}",
                                observed_value=f"{link.resolved_url} -> {obs}",
                                expected_value="HTTP status < 400",
                                rule_severity="High",
                                rule_category="Functional",
                                rule_explanation=f"Link '{link.text}' points to {link.resolved_url}, which returned {obs}.",
                                rule_impact="Users clicking this link hit an error page or dead end.",
                                rule_fix="Update the href to a working route or restore the missing page.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"broken_link:{link.resolved_url}:{status_code or 'err'}",
                            )
                        )
                    else:
                        checks.append(
                            CheckResult(
                                check_id=cid,
                                check_type="link",
                                status="pass",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=link.selector,
                                region="Navigation / Links",
                                title=f"Link reachable (HTTP {status_code}): {link.text or link.resolved_url}",
                                observed_value=f"HTTP {status_code}",
                                expected_value="HTTP < 400",
                            )
                        )

                # 2. Images check (load + alt text)
                for idx, img in enumerate(inv.images):
                    cid_load = f"img_load_{slug}_{idx}"
                    if not img.complete or img.natural_width == 0:
                        ev_path = evidence_dir / f"{cid_load}.png"
                        rel_ev = await capture_evidence_screenshot(page, [img.selector], ev_path, run_dir)
                        checks.append(
                            CheckResult(
                                check_id=cid_load,
                                check_type="image",
                                status="fail",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=img.selector,
                                region="Media / Images",
                                title=f"Broken or missing image: {img.src or img.selector}",
                                observed_value=f"complete={img.complete}, naturalWidth={img.natural_width}",
                                expected_value="complete=true and naturalWidth > 0",
                                rule_severity="High",
                                rule_category="Visual",
                                rule_explanation=f"Image '{img.src}' failed to load (naturalWidth=0).",
                                rule_impact="Users see a broken image icon and missing visual context.",
                                rule_fix="Verify the image file path, deployment asset, and server 200 response.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"broken_image:{img.resolved_src or img.src}",
                            )
                        )
                    else:
                        checks.append(
                            CheckResult(
                                check_id=cid_load,
                                check_type="image",
                                status="pass",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=img.selector,
                                region="Media / Images",
                                title=f"Image loaded ({img.natural_width}x{img.natural_height}): {img.src}",
                                observed_value=f"naturalWidth={img.natural_width}",
                                expected_value="naturalWidth > 0",
                            )
                        )

                    cid_alt = f"img_alt_{slug}_{idx}"
                    if not img.has_alt_attr or img.alt is None:
                        ev_path = evidence_dir / f"{cid_alt}.png"
                        rel_ev = await capture_evidence_screenshot(page, [img.selector], ev_path, run_dir)
                        checks.append(
                            CheckResult(
                                check_id=cid_alt,
                                check_type="image",
                                status="fail",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=img.selector,
                                region="Accessibility",
                                title=f"Image missing alt attribute: {img.src or img.selector}",
                                observed_value="alt attribute absent",
                                expected_value="Descriptive alt text (or alt='' if purely decorative)",
                                rule_severity="Low",
                                rule_category="Accessibility",
                                rule_explanation=f"<img> element for '{img.src}' has no alt attribute.",
                                rule_impact="Screen reader users cannot perceive the image purpose.",
                                rule_fix="Add a concise, descriptive alt attribute to the <img> tag.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"missing_alt:{img.resolved_src or img.src}",
                            )
                        )
                    else:
                        checks.append(
                            CheckResult(
                                check_id=cid_alt,
                                check_type="image",
                                status="pass",
                                page_url=inv.url,
                                screen_size="1440x900",
                                selector=img.selector,
                                region="Accessibility",
                                title=f"Image has alt attribute: {img.src}",
                                observed_value=f"alt='{img.alt[:60]}'",
                                expected_value="alt attribute present",
                            )
                        )

                # 3. Console & network error checks
                cid_console = f"console_{slug}"
                if inv.console_errors:
                    summary = "; ".join(f"[{e.type}] {e.text}" for e in inv.console_errors[:3])
                    checks.append(
                        CheckResult(
                            check_id=cid_console,
                            check_type="console",
                            status="fail",
                            page_url=inv.url,
                            screen_size="1440x900",
                            region="Runtime Console",
                            title=f"JavaScript console/runtime error ({len(inv.console_errors)} detected)",
                            observed_value=summary[:300],
                            expected_value="Zero console.error or uncaught pageerror exceptions",
                            rule_severity="High",
                            rule_category="Functional",
                            rule_explanation=f"Page logged runtime JS errors: {summary}",
                            rule_impact="Broken scripts can silently disable analytics, interactive widgets, or forms.",
                            rule_fix="Resolve the uncaught exception and guard optional globals before invocation.",
                            evidence_screenshot=inv.screenshots.get("1440x900", ""),
                            dedupe_key=f"console_err:{inv.console_errors[0].text[:80]}",
                        )
                    )
                else:
                    checks.append(
                        CheckResult(
                            check_id=cid_console,
                            check_type="console",
                            status="pass",
                            page_url=inv.url,
                            screen_size="1440x900",
                            region="Runtime Console",
                            title="Zero JavaScript console/runtime errors",
                            observed_value="0 errors",
                            expected_value="0 errors",
                        )
                    )

                cid_net = f"network_{slug}"
                if inv.network_errors:
                    summary = "; ".join(f"{e.method} {e.url} ({e.failure_text})" for e in inv.network_errors[:3])
                    checks.append(
                        CheckResult(
                            check_id=cid_net,
                            check_type="network",
                            status="fail",
                            page_url=inv.url,
                            screen_size="1440x900",
                            region="Network Requests",
                            title=f"Failed network request(s) during page load ({len(inv.network_errors)})",
                            observed_value=summary[:300],
                            expected_value="All page subresources load with HTTP < 400",
                            rule_severity="High",
                            rule_category="Functional",
                            rule_explanation=f"Subresource requests failed during load: {summary}",
                            rule_impact="Missing assets or failing API calls degrade visuals and functionality.",
                            rule_fix="Fix broken asset URLs or backend endpoints returning 4xx/5xx.",
                            evidence_screenshot=inv.screenshots.get("1440x900", ""),
                            dedupe_key=f"net_err:{inv.network_errors[0].url}",
                        )
                    )
                else:
                    checks.append(
                        CheckResult(
                            check_id=cid_net,
                            check_type="network",
                            status="pass",
                            page_url=inv.url,
                            screen_size="1440x900",
                            region="Network Requests",
                            title="All page subresources loaded cleanly",
                            observed_value="0 failed network requests",
                            expected_value="0 failed requests",
                        )
                    )

                # 4. Layout & visibility checks across all 3 viewports
                for vp_name, width, height in VIEWPORTS:
                    vp_str = f"{width}x{height}"
                    await page.set_viewport_size({"width": width, "height": height})
                    await asyncio.sleep(0.22)
                    layout = await page.evaluate(_LAYOUT_CHECK_JS)
                    vis = layout["visibility"]

                    # Visibility checks (check on desktop and mobile)
                    if vp_name in {"desktop", "mobile"}:
                        checks.append(
                            CheckResult(
                                check_id=f"vis_h1_{slug}_{vp_str}",
                                check_type="visibility",
                                status="pass" if vis["h1Visible"] else "fail",
                                page_url=inv.url,
                                screen_size=vp_str,
                                selector="h1",
                                region="Page Header / Hero",
                                title="Main H1 heading is visible" if vis["h1Visible"] else "Main H1 heading missing or hidden",
                                observed_value=f"h1Count={vis['h1Count']}, visible={vis['h1Visible']}",
                                expected_value="Visible <h1> heading",
                                rule_severity="Medium",
                                rule_category="Accessibility",
                                rule_explanation="No visible <h1> heading was found on this viewport.",
                                rule_impact="Visitors and screen readers lack clear page hierarchy.",
                                rule_fix="Ensure a visible <h1> exists above the fold.",
                                evidence_screenshot=inv.screenshots.get(vp_str, ""),
                                dedupe_key=f"vis_h1:{inv.url}",
                            )
                        )
                        if vis["navPresent"]:
                            checks.append(
                                CheckResult(
                                    check_id=f"vis_nav_{slug}_{vp_str}",
                                    check_type="visibility",
                                    status="pass" if vis["navVisible"] else "fail",
                                    page_url=inv.url,
                                    screen_size=vp_str,
                                    selector="nav",
                                    region="Navigation",
                                    title="Primary navigation is visible" if vis["navVisible"] else "Navigation element hidden",
                                    observed_value=f"navVisible={vis['navVisible']}",
                                    expected_value="Visible navigation landmark",
                                    rule_severity="Medium",
                                    rule_category="Responsive",
                                    rule_explanation="The <nav> landmark is hidden without a visible toggle.",
                                    rule_impact="Users may struggle to navigate between pages.",
                                    rule_fix="Ensure navigation links or menu toggle remain visible.",
                                    evidence_screenshot=inv.screenshots.get(vp_str, ""),
                                    dedupe_key=f"vis_nav:{inv.url}",
                                )
                            )
                        if vis["ctaPresent"]:
                            checks.append(
                                CheckResult(
                                    check_id=f"vis_cta_{slug}_{vp_str}",
                                    check_type="visibility",
                                    status="pass" if vis["ctaVisible"] else "fail",
                                    page_url=inv.url,
                                    screen_size=vp_str,
                                    region="Primary CTA",
                                    title="Primary CTA is visible" if vis["ctaVisible"] else "Primary CTA is hidden",
                                    observed_value=f"ctaVisible={vis['ctaVisible']}",
                                    expected_value="Visible call-to-action button/link",
                                    rule_severity="Medium",
                                    rule_category="Visual",
                                    rule_explanation="Primary call-to-action control is not visible.",
                                    rule_impact="Conversions drop when primary actions are hidden.",
                                    rule_fix="Keep primary CTA visible across breakpoints.",
                                    evidence_screenshot=inv.screenshots.get(vp_str, ""),
                                    dedupe_key=f"vis_cta:{inv.url}",
                                )
                            )
                        if vis["formPresent"]:
                            checks.append(
                                CheckResult(
                                    check_id=f"vis_form_{slug}_{vp_str}",
                                    check_type="visibility",
                                    status="pass" if vis["formVisible"] else "fail",
                                    page_url=inv.url,
                                    screen_size=vp_str,
                                    selector="form",
                                    region="Form",
                                    title="Page form is visible" if vis["formVisible"] else "Page form is hidden",
                                    observed_value=f"formVisible={vis['formVisible']}",
                                    expected_value="Visible form",
                                    rule_severity="High",
                                    rule_category="Functional",
                                    rule_explanation="Form element is not visible on this viewport.",
                                    rule_impact="Users cannot see or interact with the form.",
                                    rule_fix="Ensure form container displays properly across breakpoints.",
                                    evidence_screenshot=inv.screenshots.get(vp_str, ""),
                                    dedupe_key=f"vis_form:{inv.url}",
                                )
                            )

                    # Horizontal overflow check
                    cid_ovf = f"layout_overflow_{slug}_{vp_str}"
                    if layout["horizontalOverflow"]:
                        sels = [o["selector"] for o in layout["offscreen"][:3]]
                        ev_path = evidence_dir / f"{cid_ovf}.png"
                        rel_ev = await capture_evidence_screenshot(
                            page, sels, ev_path, run_dir, viewport=(width, height)
                        )
                        culprits = ", ".join(sels) or "documentElement"
                        checks.append(
                            CheckResult(
                                check_id=cid_ovf,
                                check_type="layout",
                                status="fail",
                                page_url=inv.url,
                                screen_size=vp_str,
                                selector=sels[0] if sels else "html",
                                region=f"Responsive Layout ({vp_str})",
                                title=f"Horizontal overflow on {vp_name} ({vp_str})",
                                observed_value=f"scrollWidth={layout['scrollW']}px > clientWidth={layout['vw']}px (culprit: {culprits})",
                                expected_value=f"scrollWidth <= {layout['vw']}px",
                                rule_severity="Medium",
                                rule_category="Responsive",
                                rule_explanation=f"Content extends beyond {layout['vw']}px viewport width ({layout['scrollW']}px), causing horizontal scrolling.",
                                rule_impact="Mobile/tablet users must pan sideways and may miss clipped content.",
                                rule_fix="Use max-width: 100%, responsive grid/flex wrapping, and avoid fixed widths wider than viewport.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"overflow:{vp_str}:{culprits}",
                            )
                        )
                    else:
                        checks.append(
                            CheckResult(
                                check_id=cid_ovf,
                                check_type="layout",
                                status="pass",
                                page_url=inv.url,
                                screen_size=vp_str,
                                region=f"Responsive Layout ({vp_str})",
                                title=f"No horizontal overflow at {vp_str}",
                                observed_value=f"scrollWidth={layout['scrollW']}px <= {layout['vw']}px",
                                expected_value="No horizontal overflow",
                            )
                        )

                    # Overlapping elements check
                    cid_ovl = f"layout_overlap_{slug}_{vp_str}"
                    if layout["overlaps"]:
                        first = layout["overlaps"][0]
                        ev_path = evidence_dir / f"{cid_ovl}.png"
                        rel_ev = await capture_evidence_screenshot(
                            page,
                            [first["selectorA"], first["selectorB"]],
                            ev_path,
                            run_dir,
                            viewport=(width, height),
                        )
                        checks.append(
                            CheckResult(
                                check_id=cid_ovl,
                                check_type="layout",
                                status="fail",
                                page_url=inv.url,
                                screen_size=vp_str,
                                selector=f"{first['selectorA']} / {first['selectorB']}",
                                region=f"Responsive Layout ({vp_str})",
                                title=f"Overlapping UI elements at {vp_str}",
                                observed_value=f"{first['desc']} (overlap {first['overlapPx']})",
                                expected_value="Non-overlapping content blocks",
                                rule_severity="High",
                                rule_category="Visual",
                                rule_explanation=f"Sibling elements {first['selectorA']} and {first['selectorB']} overlap by {first['overlapPx']} at {vp_str}.",
                                rule_impact="Text or interactive controls are obscured and hard to read or tap.",
                                rule_fix="Replace conflicting absolute offsets with normal flow spacing on narrow viewports.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"overlap:{vp_str}:{first['selectorA']}:{first['selectorB']}",
                            )
                        )
                    else:
                        checks.append(
                            CheckResult(
                                check_id=cid_ovl,
                                check_type="layout",
                                status="pass",
                                page_url=inv.url,
                                screen_size=vp_str,
                                region=f"Responsive Layout ({vp_str})",
                                title=f"No overlapping elements at {vp_str}",
                                observed_value="0 unintended element overlaps",
                                expected_value="0 overlaps",
                            )
                        )

                    # Clipped text check
                    if layout["clipped"]:
                        first_clip = layout["clipped"][0]
                        cid_clip = f"layout_clip_{slug}_{vp_str}"
                        ev_path = evidence_dir / f"{cid_clip}.png"
                        rel_ev = await capture_evidence_screenshot(
                            page, [first_clip["selector"]], ev_path, run_dir, viewport=(width, height)
                        )
                        checks.append(
                            CheckResult(
                                check_id=cid_clip,
                                check_type="layout",
                                status="fail",
                                page_url=inv.url,
                                screen_size=vp_str,
                                selector=first_clip["selector"],
                                region=f"Typography ({vp_str})",
                                title=f"Clipped text detected at {vp_str}",
                                observed_value=f"'{first_clip['text']}' clipped ({first_clip['scrollWidth']}x{first_clip['scrollHeight']} inside {first_clip['clientWidth']}x{first_clip['clientHeight']})",
                                expected_value="Text fits container without truncation",
                                rule_severity="Medium",
                                rule_category="Visual",
                                rule_explanation="Text content overflows a container with overflow:hidden.",
                                rule_impact="Important labels or copy are cut off.",
                                rule_fix="Allow wrapping or increase container height/width.",
                                evidence_screenshot=rel_ev,
                                dedupe_key=f"clipped:{vp_str}:{first_clip['selector']}",
                            )
                        )

                    # Small tap targets on tablet/mobile
                    if vp_name in {"tablet", "mobile"}:
                        cid_tap = f"layout_tap_{slug}_{vp_str}"
                        if layout["smallTargets"]:
                            first_tap = layout["smallTargets"][0]
                            ev_path = evidence_dir / f"{cid_tap}.png"
                            rel_ev = await capture_evidence_screenshot(
                                page, [first_tap["selector"]], ev_path, run_dir, viewport=(width, height)
                            )
                            checks.append(
                                CheckResult(
                                    check_id=cid_tap,
                                    check_type="layout",
                                    status="fail",
                                    page_url=inv.url,
                                    screen_size=vp_str,
                                    selector=first_tap["selector"],
                                    region=f"Touch Targets ({vp_str})",
                                    title=f"Small touch target ({first_tap['size']}) at {vp_str}",
                                    observed_value=f"'{first_tap['text']}' size={first_tap['size']}",
                                    expected_value=">= 32x32px (recommended 44x44px)",
                                    rule_severity="Low",
                                    rule_category="Accessibility",
                                    rule_explanation=f"Interactive control '{first_tap['text']}' is only {first_tap['size']}.",
                                    rule_impact="Touch users may mistap small controls on mobile.",
                                    rule_fix="Increase min-width and min-height/padding to at least 44x44px.",
                                    evidence_screenshot=rel_ev,
                                    dedupe_key=f"small_tap:{vp_str}:{first_tap['selector']}",
                                )
                            )
                        else:
                            checks.append(
                                CheckResult(
                                    check_id=cid_tap,
                                    check_type="layout",
                                    status="pass",
                                    page_url=inv.url,
                                    screen_size=vp_str,
                                    region=f"Touch Targets ({vp_str})",
                                    title=f"Interactive tap targets meet minimum size at {vp_str}",
                                    observed_value="All checked controls >= 32x32px",
                                    expected_value=">= 32x32px",
                                )
                            )
            finally:
                await page.close()

            # 5. Buttons check (fresh page state per button)
            if on_progress:
                await on_progress("Testing interactive buttons", inv.url, len(checks), "")
            await _run_button_checks(context, inv, run_dir, evidence_dir, checks)

            # 6. Forms check (fresh page state per form test)
            if inv.forms:
                if on_progress:
                    await on_progress("Testing forms & validation", inv.url, len(checks), "")
                await _run_form_checks(context, inv, allow_form_submission, run_dir, evidence_dir, checks)
    finally:
        await http_client.aclose()
        await context.close()

    return checks


def merge_failed_checks_into_issues(checks: list[CheckResult]) -> list[IssueItem]:
    """Merge repeated failed checks across pages and screen sizes into deduplicated issues."""
    grouped: dict[str, list[CheckResult]] = {}
    for chk in checks:
        if chk.status != "fail":
            continue
        key = chk.dedupe_key or f"{chk.check_type}:{chk.page_url}:{chk.title}"
        grouped.setdefault(key, []).append(chk)

    issues: list[IssueItem] = []
    for idx, (key, items) in enumerate(grouped.items(), start=1):
        primary = items[0]
        affected_pages = list(dict.fromkeys(i.page_url for i in items))
        affected_sizes = list(dict.fromkeys(i.screen_size for i in items))
        ss = next((i.evidence_screenshot for i in items if i.evidence_screenshot), "")
        issues.append(
            IssueItem(
                issue_id=f"ISS-{idx:03d}",
                source="code_check",
                badge=None,
                title=primary.title,
                category=primary.rule_category,
                severity=primary.rule_severity,
                severity_reason=f"Rule-based classification for {primary.check_type} failure.",
                explanation=primary.rule_explanation or primary.observed_value,
                user_impact=primary.rule_impact or "Impacts user experience or core site reliability.",
                suggested_fix=primary.rule_fix or "Inspect the failing element and resolve the underlying defect.",
                confidence=1.0,
                page_url=primary.page_url,
                affected_pages=affected_pages,
                screen_size=primary.screen_size,
                affected_screen_sizes=affected_sizes,
                selector=primary.selector,
                region=primary.region,
                observed_value=primary.observed_value,
                screenshot_path=ss,
                occurrences=len(items),
                ai_triaged=False,
            )
        )
    return issues
