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


def _extract_links(html: str, base_url: str) -> set[str]:
    """Collect crawlable URLs from HTML (prefer rendered DOM via page.content())."""
    soup = BeautifulSoup(html, "html.parser")
    out: set[str] = set()
    for tag in soup.find_all(["a", "link", "area"], href=True):
        href = tag["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        abs_url = urljoin(base_url, href)
        out.add(_normalize_url(abs_url))
    for tag in soup.find_all(["iframe", "img", "source", "video", "audio"], src=True):
        src = tag["src"].strip()
        if not src or src.startswith(("javascript:", "data:")):
            continue
        abs_url = urljoin(base_url, src)
        out.add(_normalize_url(abs_url))
    return out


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
    max_main_aria_clicks = 14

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

        # Article/main disclosure toggles only (fast, bounded).
        try:
            clicked = await page.evaluate(
                """(max) => {
                    const pickRoot = () =>
                        document.querySelector("main") ||
                        document.querySelector('[role="main"]') ||
                        document.querySelector("article") ||
                        document.querySelector(".article__body") ||
                        document.querySelector(".article-body") ||
                        document.body;
                    const root = pickRoot();
                    const sel =
                        'button[aria-expanded="false"],[role="button"][aria-expanded="false"]';
                    let n = 0;
                    for (const el of root.querySelectorAll(sel)) {
                        if (n >= max) break;
                        const r = el.getBoundingClientRect();
                        if (r.width < 1 || r.height < 1) continue;
                        if (r.bottom < 0 || r.top > window.innerHeight) continue;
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

    if not seeds:
        print(
            "No seed URLs (add seeds to portals.json or pass --seeds …).",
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
    queue: deque[tuple[str, int]] = deque((u, 0) for u in seeds)
    manifest: list[dict] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx_kwargs: dict = {"user_agent": DEFAULT_UA}
        if state_path is not None:
            ctx_kwargs["storage_state"] = str(state_path)
        context = await browser.new_context(**ctx_kwargs)
        page = await context.new_page()

        while queue and len(visited) < args.max_pages:
            url, depth = queue.popleft()
            if url in visited:
                continue
            if max_depth is not None and depth > max_depth:
                continue
            pu = urlparse(url)
            if pu.scheme not in ("http", "https"):
                continue
            if args.same_site_only and not any(_same_registrable_domain(url, s) for s in seeds):
                continue

            visited.add(url)
            if not getattr(args, "quiet", False):
                qsz = len(queue)
                print(
                    f"[mirror {len(visited)}/{args.max_pages} queue={qsz}] {url}",
                    file=sys.stderr,
                    flush=True,
                )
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

            if fmt == "pdf":
                fname = f"{safe_name}_{h}.pdf"
                fpath = out_root / fname
                foldables_expand_timed_out = False
                expand_timeout = float(getattr(args, "expand_timeout", 40) or 40)
                pdf_timeout = float(getattr(args, "pdf_timeout", 240) or 240)
                if args.expand_foldables:
                    try:
                        await asyncio.wait_for(
                            expand_foldables_before_pdf(page),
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

            html_for_links = await page.content()
            for link in _extract_links(html_for_links, url):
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
                    queue.append((link, next_depth))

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
        "--no-expand-foldables",
        dest="expand_foldables",
        action="store_false",
        default=True,
        help="Skip accordion/disclosure expansion before PDF (default: expand).",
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
