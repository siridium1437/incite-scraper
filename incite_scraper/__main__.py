"""
CLI for saving a logged-in browser session and mirroring allowed pages.

Usage (after: pip install -r requirements.txt && playwright install chromium):

  1) IRIS (Incite): save session — browser opens at login; sign in, then press Enter:
       python -m incite_scraper save-session \\
         --start-url https://irisportal.incitetax.com/login

  2) Mirror from seeds (use your real dashboard/library URLs after you explore the app):
       python -m incite_scraper mirror --state-file ./auth-state.json \\
         --seeds https://irisportal.incitetax.com/ \\
         --out ./mirror_output --max-pages 200

Only archive content your membership permits. Respect site Terms of Service.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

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
    soup = BeautifulSoup(html, "html.parser")
    out: set[str] = set()
    for tag in soup.find_all(["a", "link"], href=True):
        href = tag["href"].strip()
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(base_url, href)
        out.add(_normalize_url(abs_url))
    for tag in soup.find_all(["iframe", "script", "img", "source"], src=True):
        src = tag["src"].strip()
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


async def cmd_save_session(args: argparse.Namespace) -> None:
    out = Path(args.state_file).expanduser().resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=bool(args.headless))
        context = await browser.new_context(user_agent=DEFAULT_UA)
        page = await context.new_page()
        await page.goto(args.start_url, wait_until="networkidle", timeout=120_000)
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
    state_path = Path(args.state_file).expanduser().resolve()
    if not state_path.is_file():
        print(f"Missing state file: {state_path}", file=sys.stderr)
        sys.exit(1)
    out_root = Path(args.out).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    seeds = [_normalize_url(u) for u in args.seeds]

    visited: set[str] = set()
    queue: list[str] = list(seeds)
    manifest: list[dict] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(
            storage_state=str(state_path),
            user_agent=DEFAULT_UA,
        )
        page = await context.new_page()

        while queue and len(visited) < args.max_pages:
            url = queue.pop(0)
            if url in visited:
                continue
            pu = urlparse(url)
            if pu.scheme not in ("http", "https"):
                continue
            if args.same_site_only and not any(_same_registrable_domain(url, s) for s in seeds):
                continue

            visited.add(url)
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=90_000)
            except Exception as e:
                manifest.append({"url": url, "error": str(e)})
                continue

            status = resp.status if resp else None
            ctype = resp.headers.get("content-type") if resp else None
            body = await resp.body() if resp else b""

            ext = _guess_extension(ctype, url)
            h = hashlib.sha256(url.encode()).hexdigest()[:16]
            safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", pu.path)[:80] or "index"
            fname = f"{safe_name}_{h}{ext}"
            fpath = out_root / fname
            fpath.write_bytes(body)

            manifest.append(
                {
                    "url": url,
                    "status": status,
                    "content_type": ctype,
                    "saved_path": str(fpath.relative_to(out_root)),
                }
            )

            if ctype and "text/html" in ctype.lower():
                html = body.decode(errors="replace")
                for link in _extract_links(html, url):
                    pl = urlparse(link)
                    if pl.scheme not in ("http", "https"):
                        continue
                    if args.same_site_only and not any(_same_registrable_domain(link, s) for s in seeds):
                        continue
                    if link not in visited and link not in queue:
                        queue.append(link)

            await asyncio.sleep(args.delay)

        await browser.close()

    manifest_path = out_root / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(
        f"Wrote {len(manifest)} responses under {out_root}; manifest: {manifest_path}",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Membership session save + mirror.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_save = sub.add_parser("save-session", help="Open browser; save storage state after login.")
    p_save.add_argument(
        "--start-url",
        default=IRIS_LOGIN_URL,
        help=f"Login or portal URL (default: IRIS {IRIS_LOGIN_URL}).",
    )
    p_save.add_argument(
        "--state-file",
        default="./auth-state.json",
        help="Where to write Playwright storage state (cookies, localStorage).",
    )
    p_save.add_argument(
        "--headless",
        action="store_true",
        help="Do not show browser (you cannot complete interactive login).",
    )
    p_save.set_defaults(func=cmd_save_session)

    p_mirror = sub.add_parser("mirror", help="Fetch pages using saved session.")
    p_mirror.add_argument("--state-file", default="./auth-state.json")
    p_mirror.add_argument(
        "--seeds",
        nargs="+",
        default=[IRIS_PORTAL_ORIGIN + "/"],
        help=(
            "Starting URLs after login (dashboard, library, etc.). "
            f"Default: {IRIS_PORTAL_ORIGIN}/"
        ),
    )
    p_mirror.add_argument("--out", default="./mirror_output")
    p_mirror.add_argument("--max-pages", type=int, default=150)
    p_mirror.add_argument("--delay", type=float, default=0.35, help="Seconds between requests.")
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
    asyncio.run(args.func(args))


if __name__ == "__main__":
    main()
