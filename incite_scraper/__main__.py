"""
CLI for saving a logged-in browser session and mirroring allowed pages.

Usage (after: pip install -r requirements.txt && playwright install chromium):

  List configured portals:
       python -m incite_scraper list-portals

  1) IRIS (Incite): save session — browser opens at login; sign in, then press Enter:
       python -m incite_scraper save-session --portal iris

  2) Mirror to PDF (default): breadth-first link crawl, render each HTML page with Chromium:
       python -m incite_scraper mirror --portal iris --max-pages 400

  Public crawl (no login state), Help Center example:
       python -m incite_scraper mirror --portal prime_help_center --no-session

  Raw HTML bodies instead of PDF: add --format html

Only archive content your membership permits. Respect site Terms of Service.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import json
import re
import sys
import time
from collections import deque
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.async_api import Page, async_playwright

from incite_scraper.portals import get_portal, load_portals

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Incite Tax IRIS member portal (login → session capture).
IRIS_LOGIN_URL = "https://irisportal.incitetax.com/login"
IRIS_PORTAL_ORIGIN = "https://irisportal.incitetax.com"


def _normalize_url(url: str) -> str:
    url, _frag = urldefrag(url.strip())
    return url


# Skip crawling / printing these as their own "pages" (reduces .png/.svg junk PDFs).
_STATIC_PATH_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".svg",
        ".ico",
        ".bmp",
        ".avif",
        ".css",
        ".js",
        ".mjs",
        ".map",
        ".json",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".wasm",
        ".xml",
        ".txt",
        ".csv",
        ".rss",
        ".atom",
    }
)
_VIDEO_PATH_SUFFIXES = frozenset({".mp4", ".webm", ".m4v", ".mov", ".mkv"})
_AUDIO_PATH_SUFFIXES = frozenset({".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav"})


def _path_suffix_lower(url: str) -> str:
    p = (urlparse(url).path or "").lower()
    if "." not in p.split("/")[-1]:
        return ""
    return Path(p).suffix


def _is_static_asset_url(url: str) -> bool:
    """True for images, fonts, bundles — not article HTML or video/audio."""
    suf = _path_suffix_lower(url)
    if suf in _VIDEO_PATH_SUFFIXES or suf in _AUDIO_PATH_SUFFIXES:
        return False
    if suf in _STATIC_PATH_SUFFIXES:
        return True
    return False


def _is_embedded_media_url(url: str) -> bool:
    suf = _path_suffix_lower(url)
    return suf in _VIDEO_PATH_SUFFIXES or suf in _AUDIO_PATH_SUFFIXES


def _is_direct_media_file_path(url: str) -> bool:
    return _path_suffix_lower(url) in (_VIDEO_PATH_SUFFIXES | _AUDIO_PATH_SUFFIXES)


async def _download_media_via_request(
    context,
    url: str,
    *,
    timeout_ms: int,
    max_bytes: int | None,
    body_timeout: float,
) -> tuple[int, str, bytes | None, str | None]:
    """GET media bytes without loading the file in a tab; caps size and read time.

    Returns (status, content_type, body_or_none, error_or_skip_reason).
    """
    try:
        head_r = await context.request.fetch(url, method="HEAD", timeout=timeout_ms)
        if head_r.ok:
            cl = head_r.headers.get("content-length")
            if cl and max_bytes is not None:
                try:
                    if int(cl) > max_bytes:
                        return head_r.status, "", None, "skipped_large_media"
                except ValueError:
                    pass
    except Exception:
        pass

    try:
        r = await context.request.get(url, timeout=timeout_ms)
    except Exception as e:
        return 0, "", None, str(e)
    if not r.ok:
        ct = (r.headers.get("content-type") or "").split(";")[0].strip()
        return r.status, ct, None, f"HTTP_{r.status}"
    ct = (r.headers.get("content-type") or "").split(";")[0].strip()
    try:
        data = await asyncio.wait_for(r.body(), timeout=body_timeout)
    except asyncio.TimeoutError:
        return r.status, ct, None, "media_body_read_timeout"
    if max_bytes is not None and len(data) > max_bytes:
        return r.status, ct, None, "skipped_large_media"
    return r.status, ct, data, None


def _crawl_url_high_priority(url: str) -> bool:
    """Prefer help-center article/section URLs (chevron rows) before generic pages."""
    p = (urlparse(url).path or "").lower()
    for needle in (
        "/articles/",
        "/article/",
        "/sections/",
        "/section/",
        "/posts/",
        "/community/posts/",
    ):
        if needle in p:
            return True
    return False


async def scroll_page_for_link_discovery(page: Page, *, step_ms: int = 55) -> None:
    """Scroll the document so lazy-mounted <a href> nodes (e.g. list rows) attach."""
    try:
        await page.evaluate(
            f"""async () => {{
                const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                const h = Math.max(
                    document.body?.scrollHeight || 0,
                    document.documentElement?.scrollHeight || 0
                );
                const step = Math.max(220, Math.floor(window.innerHeight * 0.9));
                for (let y = 0; y <= h; y += step) {{
                    window.scrollTo(0, y);
                    await sleep({step_ms});
                }}
                window.scrollTo(0, 0);
                await sleep(40);
            }}"""
        )
    except Exception:
        pass


def _tag_under_related_section(tag) -> bool:
    """True if a BeautifulSoup tag sits under a Zendesk-style “related articles” block."""
    needles = (
        "related-articles",
        "related_articles",
        "article-relatives",
        "article_relatives",
        "recent-articles",
        "similar-articles",
        "recommended-articles",
        "related-articles-list",
    )
    t = tag
    for _ in range(50):
        if t is None:
            break
        if not hasattr(t, "get"):
            t = getattr(t, "parent", None)
            continue
        aid = (t.get("id") or "").lower()
        cls = t.get("class")
        blob = f"{aid} {' '.join(cls).lower() if cls else ''}"
        if any(n in blob for n in needles):
            return True
        data_el = (t.get("data-element") or "").lower()
        if "related" in data_el and "article" in data_el:
            return True
        t = t.parent
    return False


async def collect_hrefs_from_live_page(
    page: Page, *, skip_related_sections: bool = False
) -> set[str]:
    """All navigable hrefs from the live DOM, including open shadow roots (Playwright page)."""
    try:
        raw = await page.evaluate(
            """(skipRelated) => {
                const base = window.location.href;
                const out = [];
                const relatedSel =
                    '[class*="related-articles" i],' +
                    '[id*="related-articles" i],' +
                    '[class*="article-relatives" i],' +
                    '[id*="article-relatives" i],' +
                    '[class*="recent-articles" i],' +
                    '[class*="similar-articles" i],' +
                    '[class*="recommended-articles" i],' +
                    '[data-element*="related" i],' +
                    '[aria-label*="related article" i],' +
                    'aside[class*="related" i]';
                function inRelated(el) {
                    if (!skipRelated) return false;
                    try {
                        return !!el.closest(relatedSel);
                    } catch (e) {
                        return false;
                    }
                }
                function push(u) {
                    if (!u || typeof u !== "string") return;
                    const t = u.trim();
                    if (t.startsWith("mailto:") || t.startsWith("tel:") || t.startsWith("javascript:"))
                        return;
                    if (t === "#" || t.startsWith("#")) return;
                    try {
                        const abs = new URL(t, base).href.split("#")[0];
                        out.push(abs);
                    } catch (e) {}
                }
                function scanRoot(root) {
                    if (!root || !root.querySelectorAll) return;
                    root.querySelectorAll("a[href]").forEach((a) => {
                        if (!inRelated(a)) push(a.getAttribute("href"));
                    });
                    root.querySelectorAll("area[href]").forEach((a) => {
                        if (!inRelated(a)) push(a.getAttribute("href"));
                    });
                    root.querySelectorAll('[role="link"][href]').forEach((a) => {
                        if (!inRelated(a)) push(a.getAttribute("href"));
                    });
                }
                scanRoot(document);
                document.querySelectorAll("*").forEach((host) => {
                    if (host.shadowRoot) scanRoot(host.shadowRoot);
                });
                return out;
            }""",
            skip_related_sections,
        )
    except Exception:
        return set()
    if not raw:
        return set()
    return {_normalize_url(u) for u in raw if isinstance(u, str)}


def _same_registrable_domain(a: str, b: str) -> bool:
    """Loose same-site check: hostname equality or shared parent domain."""
    ha, hb = urlparse(a).hostname or "", urlparse(b).hostname or ""
    if not ha or not hb:
        return False
    if ha == hb:
        return True
    parts_a, parts_b = ha.split("."), hb.split(".")
    if len(parts_a) >= 2 and len(parts_b) >= 2:
        return parts_a[-2:] == parts_b[-2:]
    return False


def _extract_links(
    html: str, base_url: str, *, skip_related_sections: bool = False
) -> set[str]:
    """Collect content URLs: hyperlinks plus embedded video/audio only.

    Does not follow <img>, <iframe>, or generic <source> (avoids .png/.svg crawl noise).
    """
    soup = BeautifulSoup(html, "html.parser")
    out: set[str] = set()
    for tag in soup.find_all(["a", "area"], href=True):
        if skip_related_sections and _tag_under_related_section(tag):
            continue
        href = tag["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        abs_url = urljoin(base_url, href)
        out.add(_normalize_url(abs_url))
    # Embedded media only (articles often use <video><source src=…>)
    for tag in soup.find_all(["video", "audio"]):
        raw = (tag.get("src") or "").strip()
        if raw and not raw.startswith(("javascript:", "data:")):
            u = _normalize_url(urljoin(base_url, raw))
            if _is_embedded_media_url(u):
                out.add(u)
        for sub in tag.find_all("source", src=True):
            s = sub["src"].strip()
            if not s or s.startswith(("javascript:", "data:")):
                continue
            u = _normalize_url(urljoin(base_url, s))
            if _is_embedded_media_url(u):
                out.add(u)
    return out


def _sniff_html(body: bytes) -> bool:
    head = body[:8000].lstrip().lower()
    return (
        head.startswith(b"<!doctype")
        or head.startswith(b"<html")
        or head.startswith(b"<head")
    )


def _mime_is_non_document(mime: str) -> bool:
    """Skip saving/printing obvious non-article responses as PDF pages."""
    m = mime.lower().strip()
    if not m:
        return False
    if m.startswith("image/") or m.startswith("font/"):
        return True
    if "javascript" in m:
        return True
    if m in ("text/css", "text/css; charset=utf-8"):
        return True
    if m.startswith("application/json") or m == "application/ld+json":
        return True
    return False


def _guess_extension(content_type: str | None, url: str) -> str:
    if content_type:
        ct = content_type.split(";")[0].strip().lower()
        mapping = {
            "text/html": ".html",
            "application/pdf": ".pdf",
            "application/json": ".json",
            "text/plain": ".txt",
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/webp": ".webp",
            "application/zip": ".zip",
            "video/mp4": ".mp4",
            "video/webm": ".webm",
            "video/quicktime": ".mov",
            "audio/mpeg": ".mp3",
            "audio/mp4": ".m4a",
            "audio/ogg": ".ogg",
        }
        if ct in mapping:
            return mapping[ct]
    path = urlparse(url).path
    if "." in path.split("/")[-1]:
        return Path(path).suffix[:16] or ".bin"
    return ".bin"


async def expand_foldables_before_pdf(page: Page, *, settle_ms: int = 400) -> None:
    """Open common disclosure UIs so `page.pdf()` includes hidden panel content.

    Help-desk sites ship dozens of `aria-expanded="false"` widgets in nav chrome;
    we scope generic clicks to main/article and cap total work per page so runs
    cannot stall for minutes on one URL.
    """
    click_timeout_ms = 900
    max_rounds = 5
    max_bootstrap_clicks_per_round = 12
    max_radix_clicks_per_round = 8
    # In-page accordions only — avoids Zendesk header/sidebar megamenus.
    max_main_aria_clicks = 28

    for _ in range(max_rounds):
        changed = False

        # Native HTML <details> — set `open` without relying on click targets.
        try:
            n = await page.evaluate(
                """() => {
                    let c = 0;
                    for (const d of document.querySelectorAll('details:not([open])')) {
                        d.setAttribute('open', '');
                        c++;
                    }
                    return c;
                }"""
            )
            if n:
                changed = True
        except Exception:
            pass

        # Bootstrap accordion (collapsed header).
        acc = page.locator(".accordion-button.collapsed")
        try:
            ac = min(await acc.count(), max_bootstrap_clicks_per_round)
            for i in range(ac):
                btn = acc.nth(i)
                try:
                    if not await btn.is_visible():
                        continue
                    await btn.scroll_into_view_if_needed()
                    await btn.click(timeout=click_timeout_ms)
                    changed = True
                    await page.wait_for_timeout(60)
                except Exception:
                    continue
        except Exception:
            pass

        # Radix / Headless-style triggers (small cap).
        for sel in (
            '[data-state="closed"][role="button"]',
            "button[data-state='closed']",
            '[aria-controls][data-state="closed"]',
        ):
            loc = page.locator(sel)
            try:
                cnt = min(await loc.count(), max_radix_clicks_per_round)
                for i in range(cnt):
                    el = loc.nth(i)
                    try:
                        if not await el.is_visible():
                            continue
                        await el.scroll_into_view_if_needed()
                        await el.click(timeout=click_timeout_ms)
                        changed = True
                        await page.wait_for_timeout(50)
                    except Exception:
                        continue
            except Exception:
                pass

        # Disclosure toggles in page content (exclude header/nav/sidebars).
        try:
            clicked = await page.evaluate(
                """(max) => {
                    const sel =
                        'button[aria-expanded="false"],' +
                        '[role="button"][aria-expanded="false"],' +
                        'div[role="button"][aria-expanded="false"],' +
                        'a[role="button"][aria-expanded="false"],' +
                        'a[aria-expanded="false"][href^="#"]';
                    const inChrome = (el) => !!el.closest(
                        'header, nav, [role="navigation"], footer,' +
                        '[class*="Header"],[class*="Sidebar"],[class*="sidebar"],' +
                        '[class*="NavBar"],[class*="nav-bar"],[data-testid="header"],' +
                        '[aria-label*="navigation" i]'
                    );
                    let n = 0;
                    for (const el of document.querySelectorAll(sel)) {
                        if (n >= max) break;
                        if (inChrome(el)) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width < 1 || r.height < 1) continue;
                        el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
                        n++;
                    }
                    return n;
                }""",
                max_main_aria_clicks,
            )
            if clicked:
                changed = True
                await page.wait_for_timeout(80)
        except Exception:
            pass

        if not changed:
            break
        await page.wait_for_timeout(100)

    # Lazy panels sometimes mount after expand; nudge layout and settle paint.
    try:
        await page.evaluate(
            """() => {
                window.scrollTo(0, 0);
                const h = document.body ? document.body.scrollHeight : 0;
                window.scrollTo(0, h);
                window.scrollTo(0, 0);
            }"""
        )
    except Exception:
        pass
    await page.wait_for_timeout(settle_ms)


_CONSENT_ACCEPT_JS = r"""() => {
    const bad = (t) => {
        const s = (t || "").trim().toLowerCase();
        if (!s || s.length > 90) return true;
        if (/\breject\b/.test(s) && !/\baccept\b/.test(s)) return true;
        if (/\bcustomi[sz]e\b/.test(s) && !/\baccept\b/.test(s)) return true;
        return false;
    };
    const good = (raw) => {
        const s = raw.trim();
        const l = s.toLowerCase();
        if (bad(s)) return false;
        return (
            /^(accept(\s+all)?|allow(\s+all)?|agree(\s+all)?|ok|got\s+it!?|i\s+agree|consent|yes,?(\s+i)?(\s+)?accept)$/i.test(
                l
            ) ||
            l === "allow cookies" ||
            l === "accept cookies" ||
            l === "allow all cookies"
        );
    };
    function scan(root) {
        const q =
            'button, [role="button"], input[type="button"], input[type="submit"], ' +
            'a.button, a.btn, a[class*="Button"]';
        for (const el of root.querySelectorAll(q)) {
            const raw = (el.innerText || el.value || el.getAttribute("aria-label") || "")
                .replace(/\s+/g, " ")
                .trim();
            if (!good(raw)) continue;
            const r = el.getBoundingClientRect();
            if (r.width < 2 || r.height < 2) continue;
            el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
            if (typeof el.click === "function") el.click();
            return true;
        }
        for (const h of root.querySelectorAll("*")) {
            if (h.shadowRoot && scan(h.shadowRoot)) return true;
        }
        return false;
    }
    return scan(document);
}"""


async def _click_consent_via_js(page: Page) -> bool:
    """Click Accept / Allow all in the main document (incl. open shadow roots)."""
    try:
        ok = await page.evaluate(_CONSENT_ACCEPT_JS)
        if ok:
            await page.wait_for_timeout(320)
        return bool(ok)
    except Exception:
        return False


async def _click_consent_via_js_in_frames(page: Page) -> bool:
    any_click = False
    for fr in page.frames:
        if fr.is_detached():
            continue
        try:
            ok = await fr.evaluate(_CONSENT_ACCEPT_JS)
            if ok:
                any_click = True
                await page.wait_for_timeout(280)
        except Exception:
            continue
    return any_click


async def dismiss_cookie_banners(page: Page) -> None:
    """Click common consent buttons so banners close (works when CSS alone misses)."""
    # Strong labels first (regex on accessible name; substring match in Chromium).
    for cre in (
        r"accept\s+all",
        r"allow\s+all",
        r"accept\s+cookies",
        r"allow\s+all\s+cookies",
        r"^agree$",
        r"^i\s+agree$",
        r"^got\s+it",
    ):
        try:
            loc = page.get_by_role("button", name=re.compile(cre, re.I))
            n = min(await loc.count(), 6)
            for i in range(n):
                btn = loc.nth(i)
                try:
                    if await btn.is_visible():
                        await btn.click(timeout=2200)
                        await page.wait_for_timeout(350)
                except Exception:
                    continue
        except Exception:
            continue

    for text in (
        "Accept",
        "Accept all",
        "Allow all",
        "I agree",
        "Agree",
        "Got it",
        "OK",
        "Consent",
        "Continue",
    ):
        try:
            loc = page.get_by_role("button", name=text, exact=False)
            for i in range(min(await loc.count(), 4)):
                btn = loc.nth(i)
                try:
                    if await btn.is_visible():
                        await btn.click(timeout=1800)
                        await page.wait_for_timeout(350)
                except Exception:
                    continue
        except Exception:
            continue

    for bid in (
        "onetrust-accept-btn-handler",
        "CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
        "cookie_action_close_header",
        "cookie-law-info-accept",
        "wt-cli-accept-all-btn",
    ):
        try:
            el = page.locator(f"#{bid}").first
            if await el.count() and await el.is_visible():
                await el.click(timeout=1800)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    for sel in (
        "button.cli-plugin-button-main",
        "button.cmplz-accept",
        ".cli-accept-all-main-button",
        '[data-cli-action="accept"]',
        "button.cmplz-btn.cmplz-accept",
        ".cmplz-accept",
    ):
        try:
            el = page.locator(sel).first
            if await el.count() and await el.is_visible():
                await el.click(timeout=1800)
                await page.wait_for_timeout(300)
        except Exception:
            pass

    await _click_consent_via_js(page)
    await _click_consent_via_js_in_frames(page)


async def remove_obvious_cookie_overlays(page: Page) -> None:
    """Hide small fixed/sticky blocks whose copy looks like a cookie/privacy banner."""
    try:
        await page.evaluate(
            """() => {
                const rx = /(by continuing|we use cookies|cookie policy|privacy policy|consent to)/i;
                const nodes = document.querySelectorAll(
                    'div, section, aside, dialog, [role="dialog"]'
                );
                const vh = window.innerHeight || 800;
                const vw = window.innerWidth || 1200;
                for (const el of nodes) {
                    const t = (el.innerText || '').trim();
                    if (t.length < 20 || t.length > 900) continue;
                    if (!rx.test(t)) continue;
                    if (el.closest('main article, article [itemprop="articleBody"]')) continue;
                    const st = window.getComputedStyle(el);
                    const pos = st.position;
                    const z = parseInt(st.zIndex, 10) || 0;
                    const cls = (el.getAttribute('class') || '').toLowerCase();
                    const modalish =
                        cls.includes('modal') ||
                        cls.includes('banner') ||
                        cls.includes('popup') ||
                        cls.includes('consent') ||
                        cls.includes('cookie') ||
                        cls.includes('cli-') ||
                        cls.includes('cmplz') ||
                        cls.includes('trustarc') ||
                        cls.includes('transcend');
                    const r = el.getBoundingClientRect();
                    const lowerBand =
                        r.bottom > vh * 0.42 &&
                        r.top > vh * 0.15 &&
                        r.width > vw * 0.35 &&
                        r.height > 55 &&
                        r.height < vh * 0.55;
                    const overlayish =
                        pos === 'fixed' ||
                        pos === 'sticky' ||
                        (pos === 'absolute' && z >= 50) ||
                        z >= 120 ||
                        modalish ||
                        lowerBand;
                    if (!overlayish) continue;
                    el.style.setProperty('display', 'none', 'important');
                    el.setAttribute('data-incite-scraper-cookie-hide', '1');
                }
            }"""
        )
    except Exception:
        pass


async def inject_pdf_cleanup_css(page: Page) -> None:
    """Hide cookie banners, chat widgets, and other chrome before print-to-PDF."""
    css = """
    #onetrust-consent-sdk, #onetrust-banner-sdk, .onetrust-pc-dark-filter,
    .ot-sdk-show-settings, [id^="onetrust-"],
    [class*="cookie" i], [id*="cookie" i], [class*="CookieConsent" i],
    [class*="consent-banner" i], [data-testid*="cookie" i],
    #cookie-law-info-bar, #cookie-law-info, .cli-bar-overlay, .cli-modal-body,
    .cli-plugin-main-link, #cliSettingsPopup, #cookie-law-info-again,
    #cmplz-cookiebanner-container, .cmplz-cookiebanner, #cmplz-manage-consent,
    .cmplz-blocked-content-container, button.cmplz-manage-consent,
    [class^="cli_"], [id^="wt-cli-"], [class*="wt-cli-"],
    [class*="gdpr" i], [id*="gdpr" i],
    [class*="privacy-banner" i], [id*="privacy-banner" i],
    iframe#web-widget, iframe[id*="web-widget"], iframe[title*="Messenger" i],
    iframe[title*="messaging" i],
    iframe[src*="zendesk.com/embeddable" i],
    iframe[src*="zendesk.com/widget" i],
    iframe[src*="zdassets.com/widget" i],
    /* Intercom Messenger chrome only — NOT intercom-interblocks-* (Zendesk article HTML). */
    .intercom-lightweight-app, #intercom-container,
    iframe#intercom-frame, iframe.intercom-messenger-frame,
    iframe[src*="intercom.io" i], iframe[src*="intercomusercontent" i],
    [class*="intercom-launcher" i], [class*="intercom-app" i],
    [id^="intercom-"]:not([id^="intercom-article" i]),
    [aria-label*="Intercom" i][role="button"],
    [aria-label*="chat" i][role="button"], [data-testid="launcher"],
    #CybotCookiebotDialog, #CybotCookiebotDialogBodyUnderlay,
    .CybotCookiebotDialog, [id^="CybotCookiebotDialog"],
    [class*="truste" i], [id*="truste" i],
    [class*="transcend" i], [data-testid*="consent" i],
    [class*="privacy-notice" i], [class*="cookie-notice" i],
    [class*="CookieBanner" i], [class*="cookie-banner" i] {
      display: none !important;
      visibility: hidden !important;
      height: 0 !important;
      max-height: 0 !important;
      overflow: hidden !important;
      pointer-events: none !important;
      opacity: 0 !important;
    }
    """
    try:
        await page.add_style_tag(content=css)
    except Exception:
        pass


async def settle_document_for_pdf(page: Page, *, tail_ms: int = 1400) -> None:
    """Wait for late-loading scripts (consent, fonts) so captures look complete."""
    try:
        await page.wait_for_load_state("load", timeout=45_000)
    except Exception:
        pass
    try:
        await page.evaluate(
            "() => (document.fonts ? document.fonts.ready : Promise.resolve())"
        )
    except Exception:
        pass
    try:
        await page.wait_for_function(
            "() => document.readyState === 'complete'",
            timeout=15_000,
        )
    except Exception:
        pass
    # Consent / analytics often mount after the first networkidle from goto().
    try:
        await page.wait_for_load_state("networkidle", timeout=22_000)
    except Exception:
        pass
    await page.wait_for_timeout(max(200, tail_ms))


async def prepare_page_for_pdf_capture(page: Page) -> None:
    """Dismiss or hide cookie UI before foldables + PDF (clicks, DOM pass, CSS)."""
    await settle_document_for_pdf(page)
    for _ in range(4):
        await dismiss_cookie_banners(page)
        await remove_obvious_cookie_overlays(page)
        await page.wait_for_timeout(480)
    await inject_pdf_cleanup_css(page)


_LAYOUT_FINGERPRINT_JS = """() => {
    const h0 = Math.max(
        document.body ? document.body.scrollHeight : 0,
        document.documentElement ? document.documentElement.scrollHeight : 0
    );
    const root =
        document.querySelector(
            'main, [role="main"], article, [data-article], ' +
            '.article__body, .article-body, #article-container, ' +
            '[class*="ArticleBody"], [class*="article-body"]'
        ) || document.body;
    const raw = (root.innerText || "").replace(/\\s+/g, " ").trim();
    const hBucket = Math.floor(h0 / 80);
    const wBucket = Math.floor(raw.length / 40);
    return { hb: hBucket, wb: wBucket, chars: raw.length, px: h0 };
}"""


async def wait_for_layout_stable_for_pdf(
    page: Page,
    *,
    interval_ms: int = 550,
    stable_passes: int = 4,
    max_ms: int = 28_000,
    min_chars: int = 120,
) -> None:
    """Wait until main/article text and document height stop changing (lazy UIs)."""
    t0 = time.monotonic()
    buf: list[tuple[int, int]] = []
    saw_enough_text = False

    while (time.monotonic() - t0) * 1000 < max_ms:
        try:
            sig = await page.evaluate(_LAYOUT_FINGERPRINT_JS)
            hb = int(sig["hb"])
            wb = int(sig["wb"])
            ch = int(sig.get("chars") or 0)
        except Exception:
            await page.wait_for_timeout(interval_ms)
            continue
        if ch >= min_chars:
            saw_enough_text = True
        # After ~12s, accept shorter articles so we do not spin forever.
        elapsed = (time.monotonic() - t0) * 1000
        eff_min = min_chars if elapsed <= 12_000 else min(min_chars, 55)
        buf.append((hb, wb))
        if len(buf) >= stable_passes:
            if len({tuple(x) for x in buf[-stable_passes:]}) == 1 and (
                saw_enough_text or ch >= eff_min or elapsed > max_ms * 0.75
            ):
                return
        await page.wait_for_timeout(interval_ms)


async def finalize_document_for_pdf_render(
    page: Page,
    *,
    nav_timeout_ms: int,
    layout_stable_max_ms: int = 28_000,
) -> None:
    """Last-mile waits before Chromium PDF: lazy paint, network tail, layout stability."""
    try:
        await scroll_page_for_link_discovery(page)
    except Exception:
        pass
    try:
        ni_cap = min(30_000, max(12_000, nav_timeout_ms))
        await page.wait_for_load_state("networkidle", timeout=ni_cap)
    except Exception:
        pass
    try:
        await page.evaluate(
            "() => (document.fonts ? document.fonts.ready : Promise.resolve())"
        )
    except Exception:
        pass
    await wait_for_layout_stable_for_pdf(page, max_ms=layout_stable_max_ms)
    await page.wait_for_timeout(650)


def cmd_list_portals(args: argparse.Namespace) -> None:
    meta, by_id = load_portals(args.config)
    desc = meta.get("description", "")
    if desc:
        print(desc, end="\n\n", flush=True)
    for pid in sorted(by_id):
        p = by_id[pid]
        login = p.login_url or "—"
        sess = p.session_file or "—"
        print(f"{p.id}", flush=True)
        print(f"  label:      {p.label}", flush=True)
        print(f"  access:     {p.access}", flush=True)
        print(f"  automate:   {p.automate}", flush=True)
        print(f"  auth:       {'required' if p.requires_auth else 'none (public)'}", flush=True)
        print(f"  login_url:  {login}", flush=True)
        print(f"  session:    {sess}", flush=True)
        print(f"  mirror_dir: {p.mirror_dir}", flush=True)
        print(flush=True)


async def cmd_save_session(args: argparse.Namespace) -> None:
    config_path = getattr(args, "config", None)
    portal = None
    if getattr(args, "portal", None):
        portal = get_portal(args.portal, config_path)
        if not portal.automate:
            print(
                f"Portal {portal.id!r} is not automatable (manual workflow).",
                file=sys.stderr,
            )
            sys.exit(2)
        if not portal.requires_auth:
            print(
                "This portal has no login capture; use "
                "`python -m incite_scraper mirror --portal "
                f"{portal.id}` (public mirrors skip session storage).",
                file=sys.stderr,
            )
            sys.exit(2)
        if not portal.login_url or not portal.session_file:
            print(
                f"Portal {portal.id!r} has no login_url/session_file; cannot save-session.",
                file=sys.stderr,
            )
            sys.exit(2)

    if portal:
        start_url = args.start_url or portal.login_url
        state_target = args.state_file or portal.session_file
        assert start_url and state_target
    else:
        start_url = args.start_url or IRIS_LOGIN_URL
        state_target = args.state_file or "./auth-state.json"

    if portal and portal.access == "pending":
        print(
            f"Note: portal {portal.id!r} is access=pending — continue only if you can sign in.",
            file=sys.stderr,
        )

    out = Path(state_target).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=bool(args.headless))
        context = await browser.new_context(user_agent=DEFAULT_UA)
        page = await context.new_page()
        await page.goto(start_url, wait_until="networkidle", timeout=120_000)
        if not args.headless:
            print(
                "Log in completely in the browser window. When you see your "
                "member dashboard or library, return here and press Enter.",
                flush=True,
            )
            await asyncio.to_thread(input)
        await context.storage_state(path=str(out))
        await browser.close()
    print(f"Saved session to {out}", flush=True)


async def cmd_mirror(args: argparse.Namespace) -> None:
    config_path = getattr(args, "config", None)
    portal = None
    if getattr(args, "portal", None):
        portal = get_portal(args.portal, config_path)
        if not portal.automate:
            print(
                f"Portal {portal.id!r} is not automatable ({portal.access}); "
                "see portals.json / README for manual steps.",
                file=sys.stderr,
            )
            sys.exit(2)

    raw_seeds = list(args.seeds or [])
    if portal:
        seeds_src = raw_seeds if raw_seeds else portal.seeds
    else:
        seeds_src = raw_seeds if raw_seeds else [IRIS_PORTAL_ORIGIN + "/"]
    seeds = list(dict.fromkeys(_normalize_url(u) for u in seeds_src))
    seeds = [u for u in seeds if not _is_static_asset_url(u)]

    if not seeds:
        print(
            "No seed URLs (add seeds to portals.json or pass --seeds …). "
            "(Static asset URLs like .png/.svg are ignored.)",
            file=sys.stderr,
        )
        sys.exit(2)

    no_session = bool(getattr(args, "no_session", False))
    if portal and portal.requires_auth is False:
        no_session = True

    if portal:
        out_root = Path(args.out or portal.mirror_dir).expanduser().resolve()
        state_arg = args.state_file or portal.session_file
    else:
        out_root = Path(args.out or "./mirror_output").expanduser().resolve()
        state_arg = args.state_file or "./auth-state.json"

    state_path: Path | None
    if no_session:
        state_path = None
    else:
        state_path = Path(state_arg).expanduser().resolve() if state_arg else None
        if not state_path or not state_path.is_file():
            print(f"Missing state file: {state_path}", file=sys.stderr)
            sys.exit(1)

    out_root.mkdir(parents=True, exist_ok=True)

    if portal and portal.access == "pending":
        print(
            f"Note: portal {portal.id!r} is access=pending — mirror may stop at login walls.",
            file=sys.stderr,
        )

    fmt = args.output_format
    wait_until = args.wait_until or (
        "networkidle" if fmt == "pdf" else "domcontentloaded"
    )
    timeout_ms = int(args.timeout * 1000)
    max_depth = args.max_depth

    visited: set[str] = set()
    enqueued: set[str] = set(seeds)
    use_link_priority = getattr(args, "link_priority", True)
    queue_pri: deque[tuple[str, int]] = deque()
    queue_std: deque[tuple[str, int]] = deque()
    if use_link_priority:
        for u in seeds:
            if _crawl_url_high_priority(u):
                queue_pri.append((u, 0))
            else:
                queue_std.append((u, 0))
    else:
        queue_std.extend((u, 0) for u in seeds)
    manifest: list[dict] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx_kwargs: dict = {"user_agent": DEFAULT_UA}
        if fmt == "pdf":
            # Taller viewport helps lazy below-the-fold content paint before PDF.
            ctx_kwargs["viewport"] = {"width": 1400, "height": 2400}
        if state_path is not None:
            ctx_kwargs["storage_state"] = str(state_path)
        context = await browser.new_context(**ctx_kwargs)
        page = await context.new_page()

        while (queue_pri or queue_std) and len(visited) < args.max_pages:
            if queue_pri:
                url, depth = queue_pri.popleft()
            else:
                url, depth = queue_std.popleft()
            if url in visited:
                continue
            if max_depth is not None and depth > max_depth:
                continue
            pu = urlparse(url)
            if pu.scheme not in ("http", "https"):
                continue
            if args.same_site_only and not any(_same_registrable_domain(url, s) for s in seeds):
                continue
            if _is_static_asset_url(url):
                continue

            visited.add(url)
            if not getattr(args, "quiet", False):
                qsz = len(queue_pri) + len(queue_std)
                print(
                    f"[mirror {len(visited)}/{args.max_pages} queue={qsz}] {url}",
                    file=sys.stderr,
                    flush=True,
                )

            max_media_mb = float(getattr(args, "max_media_mb", 400) or 400)
            max_media_bytes = None if max_media_mb <= 0 else int(max_media_mb * 1024 * 1024)
            media_body_timeout = float(getattr(args, "media_body_timeout", 180) or 180)

            # Direct .mp4/.webm/… URLs: never page.goto (player buffers whole file) or resp.body().
            if _is_direct_media_file_path(url):
                h = hashlib.sha256(url.encode()).hexdigest()[:16]
                safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", pu.path)[:80] or "index"
                path_suf = _path_suffix_lower(url)
                st_m, ct_m, blob_m, err_m = await _download_media_via_request(
                    context,
                    url,
                    timeout_ms=max(timeout_ms, 120_000),
                    max_bytes=max_media_bytes,
                    body_timeout=media_body_timeout,
                )
                if err_m or blob_m is None:
                    manifest.append(
                        {
                            "url": url,
                            "depth": depth,
                            "error": err_m or "media_download_failed",
                            "status": st_m,
                            "content_type": ct_m or None,
                        }
                    )
                    await asyncio.sleep(args.delay)
                    continue
                ext = path_suf or _guess_extension(ct_m, url)
                fname = f"{safe_name}_{h}{ext}"
                fpath = out_root / fname
                fpath.write_bytes(blob_m)
                manifest.append(
                    {
                        "url": url,
                        "depth": depth,
                        "status": st_m,
                        "format": fmt,
                        "content_type": ct_m,
                        "capture": "native_media",
                        "saved_path": str(fpath.relative_to(out_root)),
                    }
                )
                await asyncio.sleep(args.delay)
                continue

            try:
                resp = await page.goto(
                    url, wait_until=wait_until, timeout=timeout_ms
                )
            except Exception as e:
                manifest.append({"url": url, "depth": depth, "error": str(e)})
                continue

            if resp is None:
                manifest.append(
                    {
                        "url": url,
                        "depth": depth,
                        "error": "navigation returned no response",
                    }
                )
                continue

            status = resp.status
            ctype = (resp.headers.get("content-type") or "").split(";")[0].strip()
            ct_lower = ctype.lower()
            path_suf = _path_suffix_lower(url)

            media_by_mime = ct_lower.startswith("video/") or ct_lower.startswith("audio/")
            media_by_octet = ct_lower in (
                "application/octet-stream",
                "binary/octet-stream",
                "application/x-mpegurl",
            ) and path_suf in (_VIDEO_PATH_SUFFIXES | _AUDIO_PATH_SUFFIXES)
            if media_by_mime or media_by_octet:
                h = hashlib.sha256(url.encode()).hexdigest()[:16]
                safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", pu.path)[:80] or "index"
                st_m, ct_m, blob_m, err_m = await _download_media_via_request(
                    context,
                    page.url,
                    timeout_ms=max(timeout_ms, 120_000),
                    max_bytes=max_media_bytes,
                    body_timeout=media_body_timeout,
                )
                if err_m or blob_m is None:
                    manifest.append(
                        {
                            "url": url,
                            "depth": depth,
                            "error": err_m or "media_download_failed",
                            "status": st_m,
                            "content_type": ct_m or None,
                        }
                    )
                    await asyncio.sleep(args.delay)
                    continue
                ext = path_suf if path_suf else _guess_extension(ct_m, url)
                if ext == ".bin":
                    ext = ".mp4" if media_by_mime and "video" in ct_lower else ext
                fname = f"{safe_name}_{h}{ext}"
                fpath = out_root / fname
                fpath.write_bytes(blob_m)
                manifest.append(
                    {
                        "url": url,
                        "depth": depth,
                        "status": st_m,
                        "format": fmt,
                        "content_type": ct_m,
                        "capture": "native_media",
                        "saved_path": str(fpath.relative_to(out_root)),
                    }
                )
                await asyncio.sleep(args.delay)
                continue

            body = await resp.body()

            h = hashlib.sha256(url.encode()).hexdigest()[:16]
            safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", pu.path)[:80] or "index"

            path_lower = (pu.path or "").lower()
            looks_pdf = path_lower.endswith(".pdf") or (
                len(body) >= 4 and body[:4] == b"%PDF"
            )
            is_pdf_bytes = looks_pdf or (
                "application/pdf" in ctype.lower()
                if ctype
                else False
            )

            entry: dict = {
                "url": url,
                "depth": depth,
                "status": status,
                "format": fmt,
            }

            if is_pdf_bytes:
                fname = f"{safe_name}_{h}.pdf"
                fpath = out_root / fname
                fpath.write_bytes(body)
                entry["content_type"] = ctype or "application/pdf"
                entry["capture"] = "native_pdf"
                entry["saved_path"] = str(fpath.relative_to(out_root))
                manifest.append(entry)
                await asyncio.sleep(args.delay)
                continue

            if _mime_is_non_document(ct_lower):
                manifest.append(
                    {
                        "url": url,
                        "depth": depth,
                        "skipped": "non_document_response",
                        "content_type": ctype,
                        "status": status,
                    }
                )
                await asyncio.sleep(args.delay)
                continue

            if fmt == "pdf" and not (
                "html" in ct_lower or "xhtml" in ct_lower or _sniff_html(body)
            ):
                manifest.append(
                    {
                        "url": url,
                        "depth": depth,
                        "skipped": "not_html_for_pdf",
                        "content_type": ctype,
                        "status": status,
                    }
                )
                await asyncio.sleep(args.delay)
                continue

            if fmt == "pdf":
                fname = f"{safe_name}_{h}.pdf"
                fpath = out_root / fname
                foldables_expand_timed_out = False
                expand_timeout = float(getattr(args, "expand_timeout", 40) or 40)
                pdf_timeout = float(getattr(args, "pdf_timeout", 240) or 240)
                if getattr(args, "strip_chrome", True):
                    await prepare_page_for_pdf_capture(page)
                else:
                    await settle_document_for_pdf(page)
                if args.expand_foldables:
                    try:
                        await asyncio.wait_for(
                            expand_foldables_before_pdf(page, settle_ms=880),
                            timeout=expand_timeout,
                        )
                    except asyncio.TimeoutError:
                        foldables_expand_timed_out = True
                        if not getattr(args, "quiet", False):
                            print(
                                f"  warning: expand_foldables timed out ({expand_timeout}s) — {url}",
                                file=sys.stderr,
                                flush=True,
                            )
                layout_cap = int(
                    getattr(args, "pdf_layout_stable_max_ms", 28_000) or 28_000
                )
                await finalize_document_for_pdf_render(
                    page,
                    nav_timeout_ms=timeout_ms,
                    layout_stable_max_ms=max(8_000, layout_cap),
                )
                if not getattr(args, "pdf_print_css", False):
                    try:
                        # Chromium defaults PDF to print CSS; many sites hide all
                        # article chrome there → blank PDFs unless we use screen.
                        await page.emulate_media(media="screen")
                    except Exception:
                        pass
                    await page.wait_for_timeout(950)
                try:
                    await asyncio.wait_for(
                        page.pdf(
                            path=str(fpath),
                            format="Letter",
                            print_background=True,
                            margin={
                                "top": "0.4in",
                                "bottom": "0.4in",
                                "left": "0.4in",
                                "right": "0.4in",
                            },
                        ),
                        timeout=pdf_timeout,
                    )
                except asyncio.TimeoutError:
                    if fpath.exists():
                        try:
                            fpath.unlink()
                        except OSError:
                            pass
                    manifest.append(
                        {
                            "url": url,
                            "depth": depth,
                            "error": f"page.pdf() timed out after {pdf_timeout}s",
                        }
                    )
                    await asyncio.sleep(args.delay)
                    continue
                entry["content_type"] = "application/pdf"
                entry["capture"] = "rendered_pdf"
                entry["foldables_expanded"] = bool(args.expand_foldables)
                if foldables_expand_timed_out:
                    entry["foldables_expand_timeout"] = True
                entry["saved_path"] = str(fpath.relative_to(out_root))
            else:
                ext = _guess_extension(ctype, url)
                fname = f"{safe_name}_{h}{ext}"
                fpath = out_root / fname
                fpath.write_bytes(body)
                entry["content_type"] = ctype
                entry["capture"] = "http_body"
                entry["saved_path"] = str(fpath.relative_to(out_root))

            manifest.append(entry)

            skip_related = getattr(args, "skip_related_links", False)
            if getattr(args, "scroll_for_links", True):
                await scroll_page_for_link_discovery(page)
            html_for_links = await page.content()
            discovered: set[str] = set(
                _extract_links(html_for_links, url, skip_related_sections=skip_related)
            )
            discovered |= await collect_hrefs_from_live_page(
                page, skip_related_sections=skip_related
            )

            for link in discovered:
                if _is_static_asset_url(link):
                    continue
                pl = urlparse(link)
                if pl.scheme not in ("http", "https"):
                    continue
                if args.same_site_only and not any(
                    _same_registrable_domain(link, s) for s in seeds
                ):
                    continue
                next_depth = depth + 1
                if max_depth is not None and next_depth > max_depth:
                    continue
                if link not in visited and link not in enqueued:
                    enqueued.add(link)
                    if use_link_priority and _crawl_url_high_priority(link):
                        queue_pri.append((link, next_depth))
                    else:
                        queue_std.append((link, next_depth))

            await asyncio.sleep(args.delay)

        await browser.close()

    manifest_path = out_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(
        f"Wrote {len(manifest)} captures ({fmt}) under {out_root}; manifest: {manifest_path}",
        flush=True,
    )


def main() -> None:
    cfg_parent = argparse.ArgumentParser(add_help=False)
    cfg_parent.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to portals.json (default: bundled incite_scraper/portals.json).",
    )

    parser = argparse.ArgumentParser(description="Membership session save + mirror.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser(
        "list-portals",
        parents=[cfg_parent],
        help="Show portal ids from portals.json (labels, access, URLs).",
    )
    p_list.set_defaults(func=cmd_list_portals)

    p_save = sub.add_parser(
        "save-session",
        parents=[cfg_parent],
        help="Open browser; save storage state after login.",
    )
    p_save.add_argument(
        "--portal",
        default=None,
        help="Use login_url and session_file from portals.json (e.g. iris, prime_learn).",
    )
    p_save.add_argument(
        "--start-url",
        default=None,
        help=f"Login URL (default: IRIS {IRIS_LOGIN_URL} if --portal omitted).",
    )
    p_save.add_argument(
        "--state-file",
        default=None,
        help="Where to write Playwright storage state (default: ./auth-state.json or portal preset).",
    )
    p_save.add_argument(
        "--headless",
        action="store_true",
        help="Do not show browser (you cannot complete interactive login).",
    )
    p_save.set_defaults(func=cmd_save_session)

    p_mirror = sub.add_parser(
        "mirror",
        parents=[cfg_parent],
        help="Fetch pages using saved session (or --no-session for public portals).",
    )
    p_mirror.add_argument(
        "--portal",
        default=None,
        help="Use seeds, mirror_dir, session from portals.json.",
    )
    p_mirror.add_argument(
        "--state-file",
        default=None,
        help="Playwright storage state path (default: ./auth-state.json or portal preset).",
    )
    p_mirror.add_argument(
        "--no-session",
        action="store_true",
        help="Do not load cookies (implies public crawl; also default for requires_auth=false portals).",
    )
    p_mirror.add_argument(
        "--seeds",
        nargs="*",
        default=[],
        metavar="URL",
        help=(
            "Starting URLs (default: IRIS home if no --portal; else portal seeds)."
        ),
    )
    p_mirror.add_argument(
        "--out",
        default=None,
        help="Output directory (default: ./mirror_output or portal mirror_dir).",
    )
    p_mirror.add_argument(
        "--max-pages",
        type=int,
        default=400,
        help="Max URLs to visit (breadth-first). Increase for full-site crawls.",
    )
    p_mirror.add_argument(
        "--max-depth",
        type=int,
        default=None,
        help="Max link hops from seed URLs (default: unlimited within --max-pages).",
    )
    p_mirror.add_argument("--delay", type=float, default=0.35, help="Seconds between requests.")
    p_mirror.add_argument(
        "--format",
        dest="output_format",
        choices=("pdf", "html"),
        default="pdf",
        help="pdf: render each HTML page to PDF (default). html: save raw HTTP bodies.",
    )
    p_mirror.add_argument(
        "--wait-until",
        choices=("domcontentloaded", "load", "networkidle"),
        default=None,
        help="Navigation wait (default: networkidle for pdf, domcontentloaded for html).",
    )
    p_mirror.add_argument(
        "--timeout",
        type=int,
        default=90,
        metavar="SEC",
        help="Per-page navigation timeout in seconds (default: 90).",
    )
    p_mirror.add_argument(
        "--max-media-mb",
        type=float,
        default=400.0,
        metavar="MB",
        help="Skip downloads when Content-Length (or body) exceeds this size in MiB (0 = no limit). Default: 400.",
    )
    p_mirror.add_argument(
        "--media-body-timeout",
        type=float,
        default=180.0,
        metavar="SEC",
        help="Max seconds to read a video/audio file body via network request (default: 180).",
    )
    p_mirror.add_argument(
        "--no-expand-foldables",
        dest="expand_foldables",
        action="store_false",
        default=True,
        help="Skip accordion/disclosure expansion before PDF (default: expand).",
    )
    p_mirror.add_argument(
        "--no-strip-chrome",
        dest="strip_chrome",
        action="store_false",
        default=True,
        help="Do not inject CSS to hide cookie banners / chat widgets before PDF (default: strip).",
    )
    p_mirror.add_argument(
        "--no-link-priority",
        dest="link_priority",
        action="store_false",
        default=True,
        help="Disable article/section-first crawl ordering (default: prioritize /articles/ etc.).",
    )
    p_mirror.add_argument(
        "--no-scroll-for-links",
        dest="scroll_for_links",
        action="store_false",
        default=True,
        help="Do not scroll the page before harvesting links (default: scroll to reveal lazy rows).",
    )
    p_mirror.add_argument(
        "--skip-related-links",
        dest="skip_related_links",
        action="store_true",
        default=False,
        help=(
            "Do not enqueue links inside “related / similar / recommended articles” blocks "
            "(Zendesk-style sidebars). Default: follow every same-site link including related "
            "sections; cycles are still prevented by visited/enqueued dedupe."
        ),
    )
    p_mirror.add_argument(
        "--expand-timeout",
        type=float,
        default=40.0,
        metavar="SEC",
        help="Max seconds for foldable expansion per page (default: 40).",
    )
    p_mirror.add_argument(
        "--pdf-timeout",
        type=float,
        default=240.0,
        metavar="SEC",
        help="Max seconds for Chromium page.pdf() per page (default: 240).",
    )
    p_mirror.add_argument(
        "--pdf-print-css",
        dest="pdf_print_css",
        action="store_true",
        default=False,
        help=(
            "Render PDF using print CSS (Chromium default). Off by default: use "
            "screen CSS, which avoids blank pages on sites that hide content for print."
        ),
    )
    p_mirror.add_argument(
        "--pdf-layout-stable-max-ms",
        type=int,
        default=28_000,
        metavar="MS",
        help=(
            "Max time to wait for layout/text to stabilize before PDF (default: 28000). "
            "Lower only if mirrors are too slow."
        ),
    )
    p_mirror.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress stderr progress lines [mirror k/N …].",
    )
    p_mirror.add_argument(
        "--same-site-only",
        action="store_true",
        default=True,
        help="Only follow links on the same registrable domain as seeds (default: on).",
    )
    p_mirror.add_argument(
        "--no-same-site-only",
        action="store_false",
        dest="same_site_only",
        help="Follow cross-domain links (use if assets live on a CDN domain).",
    )
    p_mirror.set_defaults(func=cmd_mirror)

    args = parser.parse_args()
    fn = args.func
    if inspect.iscoroutinefunction(fn):
        asyncio.run(fn(args))
    else:
        fn(args)


if __name__ == "__main__":
    main()
