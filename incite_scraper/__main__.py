"""
CLI for saving a logged-in browser session and mirroring allowed pages.

Usage (after: pip install -r requirements.txt && playwright install chromium):

  List configured portals:
       python -m incite_scraper list-portals

  1) IRIS (Incite): save session — browser opens at login; sign in, then press Enter:
       python -m incite_scraper save-session --portal iris

  2) Mirror from seeds (portal presets or explicit URLs):
       python -m incite_scraper mirror --portal iris --max-pages 200

  Public crawl (no login state):
       python -m incite_scraper mirror --portal prime_help_center --no-session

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
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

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
    seeds = [_normalize_url(u) for u in seeds_src]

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

    visited: set[str] = set()
    queue: list[str] = list(seeds)
    manifest: list[dict] = []

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx_kwargs: dict = {"user_agent": DEFAULT_UA}
        if state_path is not None:
            ctx_kwargs["storage_state"] = str(state_path)
        context = await browser.new_context(**ctx_kwargs)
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

            if resp is None:
                manifest.append(
                    {"url": url, "error": "navigation returned no response"}
                )
                continue

            status = resp.status
            ctype = resp.headers.get("content-type")
            body = await resp.body()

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
    fn = args.func
    if inspect.iscoroutinefunction(fn):
        asyncio.run(fn(args))
    else:
        fn(args)


if __name__ == "__main__":
    main()
