"""Same-origin Playwright crawler and DOM/telemetry inventory extractor."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urljoin, urlparse, urlunparse

from playwright.async_api import Browser, ConsoleMessage, Page, Request, Response

from app.config import ACTION_TIMEOUT_MS, PAGE_TIMEOUT_MS, VIEWPORTS
from app.models import (
    ButtonItem,
    ConsoleErrorItem,
    FormFieldItem,
    FormItem,
    HeadingItem,
    ImageItem,
    LinkItem,
    NetworkErrorItem,
    PageInventory,
)

ProgressCallback = Callable[[str, str, int, int, str], Awaitable[None]]


def normalize_url(url: str) -> str:
    """Normalize HTTP(S) URL by removing fragments and standardizing root slash."""
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))


def is_valid_http_url(url: str) -> bool:
    """Return True if the URL uses http or https with a non-empty host."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def same_origin(url_a: str, url_b: str) -> bool:
    """Return True if two URLs share scheme and netloc."""
    pa = urlparse(url_a)
    pb = urlparse(url_b)
    return pa.scheme.lower() == pb.scheme.lower() and pa.netloc.lower() == pb.netloc.lower()


def page_slug(url: str) -> str:
    """Generate a deterministic filesystem-safe slug for a URL."""
    parsed = urlparse(url)
    raw = (parsed.path or "home").strip("/") or "home"
    if parsed.query:
        raw = f"{raw}_{parsed.query}"
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw).strip("_")[:48] or "page"
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:8]
    return f"{safe}_{digest}"


def should_crawl_link(href: str, resolved_url: str, root_url: str) -> bool:
    """Filter out non-navigable, non-HTTP, binary, or cross-origin links."""
    href_clean = href.strip()
    if not href_clean or href_clean.startswith("#"):
        return False
    lower = href_clean.lower()
    if lower.startswith(("mailto:", "tel:", "javascript:", "data:", "blob:")):
        return False
    if not is_valid_http_url(resolved_url) or not same_origin(resolved_url, root_url):
        return False
    path_lower = urlparse(resolved_url).path.lower()
    skip_exts = (
        ".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
        ".zip", ".tar", ".gz", ".mp4", ".mp3", ".css", ".js", ".json", ".xml",
    )
    return not path_lower.endswith(skip_exts)


_INVENTORY_JS = r"""
() => {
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
        if (siblings.length > 1) {
          sel += `:nth-of-type(${siblings.indexOf(curr) + 1})`;
        }
      }
      parts.unshift(sel);
      curr = parent;
    }
    return parts.join(' > ') || el.tagName.toLowerCase();
  }

  const links = Array.from(document.querySelectorAll('a')).map(a => {
    const rawHref = (a.getAttribute('href') || '').trim();
    let resolved = '';
    try {
      if (rawHref && !rawHref.startsWith('#') && !/^(mailto:|tel:|javascript:)/i.test(rawHref)) {
        resolved = new URL(rawHref, window.location.href).href;
      }
    } catch (e) {}
    return {
      href: rawHref,
      resolved_url: resolved,
      text: (a.innerText || a.getAttribute('aria-label') || a.getAttribute('title') || '').trim().slice(0, 120),
      selector: cssPath(a),
    };
  });

  const buttonNodes = Array.from(document.querySelectorAll('button, [role="button"], input[type="button"], input[type="submit"], input[type="reset"]'));
  const buttons = buttonNodes.map(b => {
    const tag = b.tagName.toLowerCase();
    const btype = (b.getAttribute('type') || (tag === 'button' ? 'submit' : 'button')).toLowerCase();
    const text = (b.innerText || b.value || b.getAttribute('aria-label') || b.getAttribute('title') || '').trim().slice(0, 100);
    return {
      text,
      button_type: btype,
      selector: cssPath(b),
      disabled: !!b.disabled || b.getAttribute('aria-disabled') === 'true',
      is_submit: (btype === 'submit' && !!b.closest('form')),
    };
  });

  const forms = Array.from(document.querySelectorAll('form')).map(f => {
    const fields = Array.from(f.querySelectorAll('input, textarea, select')).map(inp => {
      const ftype = (inp.getAttribute('type') || inp.tagName.toLowerCase()).toLowerCase();
      let labelText = '';
      if (inp.id) {
        const lbl = document.querySelector(`label[for="${CSS.escape(inp.id)}"]`);
        if (lbl) labelText = (lbl.innerText || '').trim();
      }
      if (!labelText && inp.closest('label')) {
        labelText = (inp.closest('label').innerText || '').trim();
      }
      return {
        name: inp.getAttribute('name') || inp.id || '',
        field_type: ftype,
        tag: inp.tagName.toLowerCase(),
        required: inp.hasAttribute('required') || inp.getAttribute('aria-required') === 'true',
        selector: cssPath(inp),
        label: labelText.slice(0, 80),
      };
    });
    const submitEl = f.querySelector('button[type="submit"], button:not([type]), input[type="submit"]');
    return {
      selector: cssPath(f),
      action: f.getAttribute('action') || '',
      method: (f.getAttribute('method') || 'get').toLowerCase(),
      fields,
      submit_selector: submitEl ? cssPath(submitEl) : '',
    };
  });

  const images = Array.from(document.querySelectorAll('img')).map(img => {
    const rawSrc = (img.getAttribute('src') || '').trim();
    const hasAlt = img.hasAttribute('alt');
    return {
      src: rawSrc,
      resolved_src: img.currentSrc || img.src || '',
      alt: hasAlt ? img.getAttribute('alt') : null,
      has_alt_attr: hasAlt,
      selector: cssPath(img),
      complete: !!img.complete,
      natural_width: img.naturalWidth || 0,
      natural_height: img.naturalHeight || 0,
    };
  });

  const headings = Array.from(document.querySelectorAll('h1, h2, h3, h4, h5, h6')).map(h => ({
    level: parseInt(h.tagName.slice(1), 10),
    text: (h.innerText || '').trim().slice(0, 160),
    selector: cssPath(h),
  }));

  return { links, buttons, forms, images, headings };
}
"""


async def scroll_for_lazy_content(page: Page) -> None:
    """Scroll down and back up smoothly to trigger lazy-loaded images and sections."""
    try:
        total_height = await page.evaluate("() => document.body ? document.body.scrollHeight : 0")
        step = 600
        y = 0
        while y < total_height:
            await page.evaluate(f"window.scrollTo(0, {y})")
            await asyncio.sleep(0.12)
            y += step
        await page.evaluate("window.scrollTo(0, 0)")
        await asyncio.sleep(0.15)
    except Exception:
        pass


async def capture_viewport_screenshots(
    page: Page,
    screenshots_dir: Path,
    run_dir: Path,
    slug: str,
) -> dict[str, str]:
    """Capture full-page screenshots across desktop, tablet, and mobile viewports."""
    screenshots: dict[str, str] = {}
    for vp_name, width, height in VIEWPORTS:
        await page.set_viewport_size({"width": width, "height": height})
        await asyncio.sleep(0.25)
        filename = f"{slug}_{width}x{height}.png"
        out_path = screenshots_dir / filename
        await page.screenshot(path=str(out_path), full_page=True)
        rel_path = out_path.relative_to(run_dir).as_posix()
        screenshots[f"{width}x{height}"] = rel_path
    # Restore desktop viewport
    await page.set_viewport_size({"width": VIEWPORTS[0][1], "height": VIEWPORTS[0][2]})
    return screenshots


async def crawl_site(
    browser: Browser,
    start_url: str,
    run_dir: Path,
    max_pages: int = 8,
    max_depth: int = 2,
    on_progress: ProgressCallback | None = None,
) -> list[PageInventory]:
    """Crawl same-origin pages via BFS, collecting inventory, errors, and screenshots."""
    root_norm = normalize_url(start_url)
    screenshots_dir = run_dir / "screenshots"
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    visited: set[str] = set()
    queued: set[str] = {root_norm}
    queue: deque[tuple[str, int]] = deque([(root_norm, 0)])
    pages: list[PageInventory] = []

    context = await browser.new_context(
        viewport={"width": VIEWPORTS[0][1], "height": VIEWPORTS[0][2]},
        ignore_https_errors=False,
    )

    try:
        while queue and len(pages) < max_pages:
            current_url, depth = queue.popleft()
            if current_url in visited:
                continue
            visited.add(current_url)

            if on_progress:
                await on_progress(
                    "Crawling",
                    current_url,
                    len(visited) + len(queue),
                    len(pages),
                    "",
                )

            page = await context.new_page()
            page.set_default_timeout(ACTION_TIMEOUT_MS)
            console_errors: list[ConsoleErrorItem] = []
            network_errors: list[NetworkErrorItem] = []
            seen_console: set[str] = set()
            seen_net: set[str] = set()

            def on_console(msg: ConsoleMessage) -> None:
                if msg.type == "error":
                    txt = msg.text.strip()
                    if txt and txt not in seen_console:
                        seen_console.add(txt)
                        loc = ""
                        if msg.location:
                            loc = f"{msg.location.get('url', '')}:{msg.location.get('lineNumber', '')}"
                        console_errors.append(ConsoleErrorItem(type="console.error", text=txt[:500], location=loc))

            def on_pageerror(err: Exception) -> None:
                txt = str(err).strip()
                if txt and txt not in seen_console:
                    seen_console.add(txt)
                    console_errors.append(ConsoleErrorItem(type="pageerror", text=txt[:500]))

            def on_request_failed(req: Request) -> None:
                failure = req.failure or "Request failed"
                key = f"{req.method}:{req.url}:{failure}"
                if key not in seen_net:
                    seen_net.add(key)
                    network_errors.append(
                        NetworkErrorItem(
                            url=req.url,
                            method=req.method,
                            resource_type=req.resource_type,
                            status=None,
                            failure_text=str(failure)[:300],
                        )
                    )

            def on_response(resp: Response) -> None:
                if resp.status >= 400:
                    req = resp.request
                    # Record failed subresources and document errors (skipping external 401/403/429 noise)
                    if resp.status in {401, 403, 429} and not same_origin(resp.url, root_norm):
                        return
                    key = f"{req.method}:{resp.url}:{resp.status}"
                    if key not in seen_net:
                        seen_net.add(key)
                        network_errors.append(
                            NetworkErrorItem(
                                url=resp.url,
                                method=req.method,
                                resource_type=req.resource_type,
                                status=resp.status,
                                failure_text=f"HTTP {resp.status} {resp.status_text}".strip(),
                            )
                        )

            page.on("console", on_console)
            page.on("pageerror", on_pageerror)
            page.on("requestfailed", on_request_failed)
            page.on("response", on_response)

            inv = PageInventory(url=current_url, depth=depth)
            try:
                response = await page.goto(current_url, wait_until="domcontentloaded", timeout=PAGE_TIMEOUT_MS)
                try:
                    await page.wait_for_load_state("networkidle", timeout=4_000)
                except Exception:
                    pass
                await asyncio.sleep(0.25)

                inv.status_code = response.status if response else None
                inv.final_url = normalize_url(page.url)
                if inv.final_url not in visited:
                    visited.add(inv.final_url)

                inv.title = (await page.title()).strip()
                await scroll_for_lazy_content(page)

                raw = await page.evaluate(_INVENTORY_JS)
                inv.links = [
                    LinkItem(
                        href=item["href"],
                        resolved_url=item["resolved_url"],
                        text=item["text"],
                        selector=item["selector"],
                        is_same_origin=(
                            same_origin(item["resolved_url"], root_norm)
                            if item["resolved_url"]
                            else True
                        ),
                    )
                    for item in raw.get("links", [])
                ]
                inv.buttons = [ButtonItem(**b) for b in raw.get("buttons", [])]
                inv.forms = [
                    FormItem(
                        selector=f["selector"],
                        action=f["action"],
                        method=f["method"],
                        submit_selector=f["submit_selector"],
                        fields=[FormFieldItem(**fld) for fld in f.get("fields", [])],
                    )
                    for f in raw.get("forms", [])
                ]
                inv.images = [ImageItem(**img) for img in raw.get("images", [])]
                inv.headings = [HeadingItem(**h) for h in raw.get("headings", [])]
                inv.console_errors = console_errors
                inv.network_errors = network_errors

                slug = page_slug(current_url)
                inv.screenshots = await capture_viewport_screenshots(page, screenshots_dir, run_dir, slug)

                if depth < max_depth:
                    for link in inv.links:
                        if should_crawl_link(link.href, link.resolved_url, root_norm):
                            cand = normalize_url(link.resolved_url)
                            if cand not in visited and cand not in queued:
                                queued.add(cand)
                                queue.append((cand, depth + 1))

                latest_ss = inv.screenshots.get("1440x900", "")
                if on_progress:
                    await on_progress(
                        "Crawling",
                        current_url,
                        len(visited) + len(queue),
                        len(pages) + 1,
                        latest_ss,
                    )
            except Exception as exc:
                inv.load_error = str(exc)[:400]
                inv.console_errors = console_errors
                inv.network_errors = network_errors
            finally:
                await page.close()

            pages.append(inv)
    finally:
        await context.close()

    return pages
